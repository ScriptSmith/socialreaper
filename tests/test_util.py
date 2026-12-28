"""Helpers shared by the platform modules."""

from __future__ import annotations

import inspect
import math
import re
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from socialreaper import (
    Bluesky,
    ConfigurationError,
    Facebook,
    GitHub,
    HackerNews,
    Kick,
    Mastodon,
    Pinterest,
    Query,
    Request,
    StackExchange,
    Threads,
    Tumblr,
    Twitch,
    X,
    YouTube,
)
from socialreaper.auth import BearerAuth
from socialreaper.query import Filtered, Fixed
from socialreaper.testing import MockTransport, json_response
from socialreaper.util import (
    chunks,
    compact,
    epoch,
    handle,
    link_header,
    listify,
    note_steps,
    refuse_empty,
    rfc3339,
    segment,
    segments,
    split_list,
    split_url,
    unique,
)

from .toy import Toy, toy


def test_rfc3339():
    assert rfc3339(None) is None
    assert rfc3339("2026-11-01") == "2026-11-01T00:00:00Z"
    assert rfc3339("2026-11-01T10:00:00+10:00") == "2026-11-01T10:00:00+10:00"
    assert rfc3339("2026-11-01T10:00:00.250Z") == "2026-11-01T10:00:00.250Z"
    assert rfc3339("last week") == "last week"
    assert rfc3339(date(2026, 11, 1)) == "2026-11-01T00:00:00Z"
    assert rfc3339(datetime(2026, 11, 1, 12, 30, 5, 999)) == "2026-11-01T12:30:05Z"
    assert rfc3339(datetime(2026, 11, 1, 12, tzinfo=UTC)) == "2026-11-01T12:00:00Z"
    brisbane = timezone(timedelta(hours=10))
    assert rfc3339(datetime(2026, 11, 1, 12, tzinfo=brisbane)) == "2026-11-01T02:00:00Z"


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        (date(2026, 1, 1), 1767225600),
        (datetime(2026, 1, 1, 0, 0, 0, 999_999), 1767225600),
        (datetime(2026, 1, 1, 10, tzinfo=timezone(timedelta(hours=10))), 1767225600),
        (1767225600, 1767225600),
        (1767225600.9, 1767225600),
        (0, 0),
        (-0.5, -1),
        ("1767225600", 1767225600),
        ("1767225600.9", 1767225600),
        ("-86400", -86400),
        # Eight digits are a date, but not as a number.
        ("20260101", 1767225600),
        (20260101, 20260101),
        ("2026-01-01", 1767225600),
        (" 2026-01-01 ", 1767225600),
        ("2026-01-01T00:00", 1767225600),
        ("2026-01-01 10:00:00+10:00", 1767225600),
        ("20260101T000000Z", 1767225600),
    ],
)
def test_a_time_can_be_given_in_many_ways(value, seconds):
    assert epoch(value) == seconds
    text = (datetime(1970, 1, 1) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert rfc3339(value) == text


@pytest.mark.parametrize("words", ["yesterday", "-3 days", "2026-01", "2026_01_01"])
def test_words_that_are_no_time_go_through_unchanged(words):
    assert epoch(words) == words
    assert rfc3339(words) == words


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "a date is empty; check that the variable it comes from is set"),
        (" ", "a date is empty"),
        ("20261399", "there is no such date as '20261399'"),
        ("2026-02-30", "there is no such date as '2026-02-30'"),
        ("2026", "'2026' is not a time; for that year, give 2026-01-01"),
        (True, "True is not a time"),
        ({"year": 2026}, "{'year': 2026} is not a time"),
        (math.nan, "nan is not a time"),
        (-math.inf, "-inf is not a time"),
        ("NaN", "'NaN' is not a time"),
        (1767225600000, "1767225600000 is not a time: a number is in seconds since 1970"),
        ("1767225600000", "'1767225600000' is not a time: a number is in seconds"),
        (10**400, "is not a time: a number is in seconds"),
        (datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))), "is not a time"),
    ],
)
def test_what_cannot_be_a_time_is_refused(value, message):
    for convert in (epoch, rfc3339):
        with pytest.raises(ConfigurationError, match=re.escape(message)):
            convert(value)


RANGES = {
    "bluesky": lambda ends, **kw: Bluesky(**kw).search("a", **ends),
    "facebook": lambda ends, **kw: Facebook("t", **kw).page("1").posts(**ends),
    "github": lambda ends, **kw: GitHub(**kw).repo("a/b").commits(**ends),
    "hackernews": lambda ends, **kw: HackerNews(**kw).search("a", **ends),
    "stackexchange": lambda ends, **kw: StackExchange(**kw).questions(**ends),
    "threads": lambda ends, **kw: Threads("t", **kw).me().posts(**ends),
    "tumblr": lambda ends, **kw: Tumblr("t", **kw).blog("a").posts(**ends),
    "twitch": lambda ends, **kw: Twitch("i", "s", **kw).user(id="1").clips(**ends),
    "x": lambda ends, **kw: X("t", **kw).search("a", limit=10, **ends),
    "youtube": lambda ends, **kw: YouTube("t", **kw).search("a", **ends),
}


@pytest.mark.parametrize(
    "ends",
    [
        {"since": 1767225600, "until": 1767312000},
        {"since": 1767225600.9, "until": 1767312000.9},
        {"since": "1767225600.9", "until": "1767312000"},
        {"since": "20260101", "until": "20260102"},
    ],
)
@pytest.mark.parametrize("name", RANGES)
def test_every_platform_takes_times_as_numbers(name, ends):
    def answer(request):
        if request.url.endswith("/token"):
            return json_response({"access_token": "a", "expires_in": 3600})
        return json_response({key: [] for key in ("data", "hits", "items", "posts")})

    transport = MockTransport(answer)
    RANGES[name](ends, transport=transport).collect()
    sent = " ".join(str(value) for value in transport.requests[-1].params.values())
    seconds = "1767225600" in sent and "1767312000" in sent
    assert seconds or ("2026-01-01T00:00:00Z" in sent and "2026-01-02T00:00:00Z" in sent)


@pytest.mark.parametrize("name", RANGES)
def test_every_platform_refuses_a_date_that_does_not_exist(name):
    transport = MockTransport([])
    with pytest.raises(ConfigurationError, match="no such date as '20261399'"):
        RANGES[name]({"since": "20261399"}, transport=transport)
    assert transport.requests == []


@pytest.mark.parametrize("end", ["since", "until"])
@pytest.mark.parametrize("typed", ["", " \n"])
@pytest.mark.parametrize("name", RANGES)
def test_every_platform_refuses_an_empty_date(name, typed, end):
    transport = MockTransport([])
    with pytest.raises(ConfigurationError, match="a date is empty; check that the variable"):
        RANGES[name]({"since": "2026-01-01", end: typed}, transport=transport)
    assert transport.requests == []


@pytest.mark.parametrize("name", ["facebook", "threads"])
@pytest.mark.parametrize("text", ["2026-01-31", "yesterday", "2026-01-31T10:00:00+1000"])
def test_the_graph_apis_read_dates_and_words_themselves(name, text):
    transport = MockTransport([json_response({"data": []})])
    RANGES[name]({"since": text}, transport=transport).collect()
    assert transport.requests[0].params["since"] == text


def test_a_query_with_a_number_for_a_date_can_be_resumed(tmp_path):
    def run(since):
        pages = [{"items": [{"question_id": n}], "has_more": n < 2} for n in (1, 2)]
        client = StackExchange(transport=MockTransport([json_response(page) for page in pages]))
        return client.questions(since=since).resumable(tmp_path / "progress.json")

    assert len(run(1767225600.5).limit(1).collect()) == 1
    assert run(1767225600.5).continuing
    with pytest.raises(ConfigurationError, match="different query"):
        run(1767225600.75).collect()


def test_an_id_or_name_is_one_segment_of_a_path():
    assert segment("cli") == "cli"
    assert segment(42) == "42"
    assert segment("../orgs/acme?x=1#y") == "..%2Forgs%2Facme%3Fx%3D1%23y"
    assert segment("t:a@b", safe=":@") == "t:a@b"
    assert segment("...") == "..."
    assert segments("owner/a name") == "owner/a%20name"
    assert segments("/docs/guide/") == "docs/guide"


@pytest.mark.parametrize("typed", [".", ".."])
def test_a_dot_segment_is_refused(typed):
    with pytest.raises(ConfigurationError, match=re.escape(f"'{typed}' is not an id or a name")):
        segment(typed)
    with pytest.raises(ConfigurationError, match="is not an id or a name"):
        segments(f"a/{typed}/b")


@pytest.mark.parametrize("typed", ["", " ", None])
def test_an_empty_segment_is_refused(typed):
    with pytest.raises(ConfigurationError, match="is empty; check that the variable"):
        segment(typed)
    for path in ("", "/", "a//b"):
        with pytest.raises(ConfigurationError, match="is empty"):
            segments(path)


STARTS = {
    "facebook page": lambda typed, **kw: Facebook("t", **kw).page(typed).posts(),
    "facebook edge": lambda typed, **kw: Facebook("t", **kw).page("1").edge(typed),
    "facebook as_page": lambda typed, **kw: Facebook("t", **kw).as_page(typed),
    "github user": lambda typed, **kw: GitHub(**kw).user(typed).repos(),
    "github org": lambda typed, **kw: GitHub(**kw).org(typed).repos(),
    "github owner": lambda typed, **kw: GitHub(**kw).repo(f"{typed}/users").issues(),
    "github repo": lambda typed, **kw: GitHub(**kw).repo(f"cli/{typed}").issues(),
    "hackernews item": lambda typed, **kw: HackerNews(**kw).item(typed),
    "hackernews items": lambda typed, **kw: HackerNews(**kw).items([1, typed]),
    "hackernews user": lambda typed, **kw: HackerNews(**kw).user(typed),
    "mastodon account": lambda typed, **kw: Mastodon("m.test", **kw).account(id=typed).statuses(),
    "mastodon status": lambda typed, **kw: Mastodon("m.test", **kw).status(typed),
    "mastodon hashtag": lambda typed, **kw: Mastodon("m.test", **kw).hashtag(typed),
    "pinterest board": lambda typed, **kw: Pinterest("t", **kw).board(typed).pins(),
    "pinterest pin": lambda typed, **kw: Pinterest("t", **kw).pin(typed),
    "pinterest region": lambda typed, **kw: Pinterest("t", **kw).trending_keywords(typed),
    "stackexchange question": lambda typed, **kw: StackExchange(**kw).question(typed).answers(),
    "stackexchange questions": lambda typed, **kw: StackExchange(**kw).questions([1, typed]),
    "stackexchange joined": lambda typed, **kw: StackExchange(**kw).questions(f"1;{typed}"),
    "tumblr blog": lambda typed, **kw: Tumblr("t", **kw).blog(typed).posts(),
    "tumblr post": lambda typed, **kw: Tumblr("t", **kw).post(typed, 1).notes(),
    "x user": lambda typed, **kw: X("t", **kw).user(typed),
    "x user by id": lambda typed, **kw: X("t", **kw).user(id=typed).posts(limit=5),
    "x post": lambda typed, **kw: X("t", **kw).post(typed),
}


@pytest.mark.parametrize("typed", ["", ".", ".."])
@pytest.mark.parametrize("start", STARTS.values(), ids=STARTS)
def test_what_cannot_be_an_id_is_refused_before_any_request(start, typed):
    # Each of these used to ask another endpoint: every answer on the site, for one.
    transport = MockTransport([])
    with pytest.raises(ConfigurationError):
        start(typed, transport=transport)
    assert transport.requests == []


#: Every argument that names something and goes into a parameter, also as one of several.
NAMED = {
    "bluesky profile": lambda typed, **kw: Bluesky(**kw).profile(typed),
    "bluesky profiles": lambda typed, **kw: Bluesky(**kw).profiles(["a.test", typed]),
    "bluesky post": lambda typed, **kw: Bluesky(**kw).post(typed),
    "bluesky posts": lambda typed, **kw: Bluesky(**kw).posts([typed]),
    "bluesky feed": lambda typed, **kw: Bluesky(**kw).feed(typed),
    "bluesky list": lambda typed, **kw: Bluesky(**kw).list(typed),
    "bluesky author": lambda typed, **kw: Bluesky(**kw).search("x", author=typed),
    "bluesky mentions": lambda typed, **kw: Bluesky(**kw).search("x", mentions=typed),
    "bluesky language": lambda typed, **kw: Bluesky(**kw).search("x", language=typed),
    "bluesky domain": lambda typed, **kw: Bluesky(**kw).search("x", domain=typed),
    "bluesky url": lambda typed, **kw: Bluesky(**kw).search("x", url=typed),
    "bluesky tag": lambda typed, **kw: Bluesky(**kw).search("x", tag=typed),
    "bluesky tags": lambda typed, **kw: Bluesky(**kw).search("x", tag=["a", typed]),
    "github labels": lambda typed, **kw: GitHub(**kw).repo("o/r").issues(labels=typed),
    "github label": lambda typed, **kw: GitHub(**kw).repo("o/r").issues(labels=["a", typed]),
    "github creator": lambda typed, **kw: GitHub(**kw).repo("o/r").issues(creator=typed),
    "github head": lambda typed, **kw: GitHub(**kw).repo("o/r").pulls(head=typed),
    "github base": lambda typed, **kw: GitHub(**kw).repo("o/r").pulls(base=typed),
    "github sha": lambda typed, **kw: GitHub(**kw).repo("o/r").commits(sha=typed),
    "github path": lambda typed, **kw: GitHub(**kw).repo("o/r").commits(path=typed),
    "github author": lambda typed, **kw: GitHub(**kw).repo("o/r").commits(author=typed),
    "hackernews author": lambda typed, **kw: HackerNews(**kw).search(author=typed),
    "hackernews story": lambda typed, **kw: HackerNews(**kw).search(story=typed),
    "hackernews tags": lambda typed, **kw: HackerNews(**kw).search(tags=typed),
    "hackernews tag": lambda typed, **kw: HackerNews(**kw).search(tags=["story", typed]),
    "kick channel": lambda typed, **kw: Kick("i", "s", **kw).channel(typed),
    "kick channel by id": lambda typed, **kw: Kick("i", "s", **kw).channel(id=typed),
    "kick channels": lambda typed, **kw: Kick("i", "s", **kw).channels(["a", typed]),
    "kick channels by id": lambda typed, **kw: Kick("i", "s", **kw).channels(ids=[typed]),
    "kick user": lambda typed, **kw: Kick("i", "s", **kw).user(typed),
    "kick users": lambda typed, **kw: Kick("i", "s", **kw).users(typed),
    "kick category": lambda typed, **kw: Kick("i", "s", **kw).category(typed),
    "kick categories": lambda typed, **kw: Kick("i", "s", **kw).search_categories(typed),
    "kick categories by id": lambda typed, **kw: Kick("i", "s", **kw).categories(ids=[typed]),
    "kick streams category": lambda typed, **kw: Kick("i", "s", **kw).livestreams(
        category_id=typed
    ),
    "kick streams language": lambda typed, **kw: Kick("i", "s", **kw).livestreams(language=typed),
    "kick streams user": lambda typed, **kw: Kick("i", "s", **kw).livestreams(
        broadcaster_user_id=typed
    ),
    "kick category language": lambda typed, **kw: (
        Kick("i", "s", **kw).category(1).livestreams(language=[typed])
    ),
    "mastodon account": lambda typed, **kw: Mastodon("m.test", **kw).account(typed),
    "mastodon any": lambda typed, **kw: Mastodon("m.test", **kw).hashtag("a", any=typed),
    "mastodon none": lambda typed, **kw: Mastodon("m.test", **kw).hashtag("a", none=["b", typed]),
    "mastodon tagged": lambda typed, **kw: (
        Mastodon("m.test", **kw).account(id="1").statuses(tagged=typed)
    ),
    "mastodon search account": lambda typed, **kw: Mastodon("m.test", **kw).search_statuses(
        "x", account_id=typed
    ),
    "stackexchange site": lambda typed, **kw: StackExchange(site=typed, **kw).questions(),
    "stackexchange question site": lambda typed, **kw: StackExchange(**kw).question(1, site=typed),
    "stackexchange tagged": lambda typed, **kw: StackExchange(**kw).questions(tagged=typed),
    "stackexchange nottagged": lambda typed, **kw: StackExchange(**kw).search(
        nottagged=["a", typed]
    ),
    "stackexchange search user": lambda typed, **kw: StackExchange(**kw).search(user=typed),
    "stackexchange user name": lambda typed, **kw: StackExchange(**kw).users(inname=typed),
    "stackexchange tag name": lambda typed, **kw: StackExchange(**kw).tags(inname=typed),
    "threads post": lambda typed, **kw: Threads("t", **kw).post(typed),
    "threads profile": lambda typed, **kw: Threads("t", **kw).profile(typed),
    "threads author": lambda typed, **kw: Threads("t", **kw).search("x", author=typed),
    "threads oembed": lambda typed, **kw: Threads("t", **kw).oembed(typed),
    "tumblr post": lambda typed, **kw: Tumblr("t", **kw).post("staff", typed),
    "tumblr tagged": lambda typed, **kw: Tumblr("t", **kw).tagged(typed),
    "tumblr tag": lambda typed, **kw: Tumblr("t", **kw).blog("staff").posts(tag=["a", typed]),
    "twitch user": lambda typed, **kw: Twitch("i", "s", **kw).user(typed),
    "twitch user by id": lambda typed, **kw: Twitch("i", "s", **kw).user(id=typed),
    "twitch users": lambda typed, **kw: Twitch("i", "s", **kw).users(["a", typed]),
    "twitch users by id": lambda typed, **kw: Twitch("i", "s", **kw).users(ids=typed),
    "twitch game": lambda typed, **kw: Twitch("i", "s", **kw).game(typed),
    "twitch game by id": lambda typed, **kw: Twitch("i", "s", **kw).game(id=typed),
    "twitch game by igdb_id": lambda typed, **kw: Twitch("i", "s", **kw).game(igdb_id=typed),
    "twitch games": lambda typed, **kw: Twitch("i", "s", **kw).games([typed]),
    "twitch games by id": lambda typed, **kw: Twitch("i", "s", **kw).games(ids=[typed]),
    "twitch streams game": lambda typed, **kw: Twitch("i", "s", **kw).streams(game_id=typed),
    "twitch streams user": lambda typed, **kw: Twitch("i", "s", **kw).streams(user_id=["1", typed]),
    "twitch streams login": lambda typed, **kw: Twitch("i", "s", **kw).streams(user_login=typed),
    "twitch streams language": lambda typed, **kw: Twitch("i", "s", **kw).streams(language=typed),
    "twitch video": lambda typed, **kw: Twitch("i", "s", **kw).video(typed),
    "twitch videos": lambda typed, **kw: Twitch("i", "s", **kw).videos([typed]),
    "twitch videos language": lambda typed, **kw: (
        Twitch("i", "s", **kw).user(id="1").videos(language=typed)
    ),
    "twitch game videos language": lambda typed, **kw: (
        Twitch("i", "s", **kw).game(id="1").videos(language=typed)
    ),
    "twitch game streams language": lambda typed, **kw: (
        Twitch("i", "s", **kw).game(id="1").streams(language=typed)
    ),
    "twitch clip": lambda typed, **kw: Twitch("i", "s", **kw).clip(typed),
    "twitch clips": lambda typed, **kw: Twitch("i", "s", **kw).clips(["a", typed]),
    "twitch team": lambda typed, **kw: Twitch("i", "s", **kw).team(typed),
    "twitch team by id": lambda typed, **kw: Twitch("i", "s", **kw).team(id=typed),
    "x users": lambda typed, **kw: X("t", **kw).users(["a", typed]),
    "x users by id": lambda typed, **kw: X("t", **kw).users(ids=[1, typed]),
    "x posts": lambda typed, **kw: X("t", **kw).posts(typed),
    "x since_id": lambda typed, **kw: X("t", **kw).search("x", limit=1, since_id=typed),
    "x until_id": lambda typed, **kw: X("t", **kw).search("x", limit=1, until_id=typed),
    "x posts since_id": lambda typed, **kw: X("t", **kw).user("a").posts(limit=1, since_id=typed),
    "x posts until_id": lambda typed, **kw: X("t", **kw).user("a").posts(limit=1, until_id=typed),
    "youtube channel": lambda typed, **kw: YouTube("k", **kw).channel(typed),
    "youtube username": lambda typed, **kw: YouTube("k", **kw).channel(username=typed),
    "youtube video": lambda typed, **kw: YouTube("k", **kw).video(typed),
    "youtube videos": lambda typed, **kw: YouTube("k", **kw).videos([typed]),
    "youtube playlist": lambda typed, **kw: YouTube("k", **kw).playlist(typed),
    "youtube thread": lambda typed, **kw: YouTube("k", **kw).comment_thread(typed),
    "youtube popular region": lambda typed, **kw: YouTube("k", **kw).popular(region_code=typed),
    "youtube popular category": lambda typed, **kw: YouTube("k", **kw).popular(category_id=typed),
    "youtube search channel": lambda typed, **kw: YouTube("k", **kw).search("x", channel_id=typed),
    "youtube search region": lambda typed, **kw: YouTube("k", **kw).search("x", region_code=typed),
    "youtube search language": lambda typed, **kw: YouTube("k", **kw).search(
        "x", relevance_language=typed
    ),
    "youtube search category": lambda typed, **kw: YouTube("k", **kw).search(
        "x", video_category_id=typed
    ),
    "youtube search topic": lambda typed, **kw: YouTube("k", **kw).search("x", topic_id=typed),
}


@pytest.mark.parametrize("typed", ["", " "])
@pytest.mark.parametrize("name", [*STARTS, *NAMED])
def test_an_empty_name_is_refused_before_any_request(name, typed):
    # In a parameter it could get an empty list, or everything that the filter should have cut.
    transport = MockTransport([])
    message = "is empty; check that the variable|is not a repository name like"
    with pytest.raises(ConfigurationError, match=message):
        {**STARTS, **NAMED}[name](typed, transport=transport)
    assert transport.requests == []


def test_an_optional_argument_that_is_empty_is_named():
    with pytest.raises(ConfigurationError, match=r"^author is empty; check that the"):
        HackerNews().search(author="")
    refuse_empty(author=None, story=0)


@pytest.mark.parametrize(
    "start",
    [
        lambda **kw: Bluesky(**kw).posts([]),
        lambda **kw: Kick("i", "s", **kw).users([]),
        lambda **kw: Twitch("i", "s", **kw).videos([]),
        lambda **kw: X("t", **kw).users([]),
        lambda **kw: YouTube("k", **kw).videos([]),
    ],
)
def test_an_empty_list_of_names_has_no_items_and_makes_no_request(start):
    transport = MockTransport([])
    assert start(transport=transport).collect() == []
    assert transport.requests == []


@pytest.mark.parametrize(("typed", "name"), [("@ann", "ann"), (" ann ", "ann"), (12, "12")])
def test_a_handle_can_have_its_at_sign(typed, name):
    assert handle(typed) == name


@pytest.mark.parametrize("typed", ["", "@", " @ ", None])
def test_a_handle_without_a_name_is_refused(typed):
    with pytest.raises(ConfigurationError, match="is empty; check that the variable"):
        handle(typed)


@pytest.mark.parametrize(
    "start",
    [
        lambda typed, **kw: Bluesky(**kw).profile(typed),
        lambda typed, **kw: Bluesky(**kw).posts([typed]),
        lambda typed, **kw: Bluesky(service=typed, **kw),
        lambda typed, **kw: Mastodon(typed, **kw),
        lambda typed, **kw: Mastodon("m.test", **kw).account(typed),
        lambda typed, **kw: Mastodon("m.test", **kw).status(typed),
        lambda typed, **kw: Tumblr("t", **kw).blog(typed),
        lambda typed, **kw: Tumblr("t", **kw).post(typed, 1),
        lambda typed, **kw: YouTube("k", **kw).channel(typed),
        lambda typed, **kw: YouTube("k", **kw).videos([typed]),
        lambda typed, **kw: YouTube("k", **kw).playlist(typed),
        lambda typed, **kw: GitHub(base_url=typed, **kw),
        lambda typed, **kw: GitHub("t", base_url=typed, **kw),
        lambda typed, **kw: Threads("t", base_url=typed, **kw),
    ],
)
def test_a_malformed_url_is_a_configuration_error(start):
    transport = MockTransport([])
    with pytest.raises(ConfigurationError, match="is not a valid URL"):
        start("https://[half/x", transport=transport)
    assert transport.requests == []


def test_the_message_about_a_malformed_url_has_no_password():
    with pytest.raises(ConfigurationError) as caught:
        split_url("https://ann:hunter2@[half/x?token=abc")
    assert str(caught.value) == "'[half/x?token=abc' is not a valid URL"
    with pytest.raises(ConfigurationError, match=r"^base_url is not a valid URL$"):
        split_url("https://[half", "base_url")
    assert split_url("https://ann.test/x").netloc == "ann.test"


@pytest.mark.parametrize(
    ("typed", "values"),
    [
        (None, []),
        ([], []),
        ("a", ["a"]),
        ("a,b", ["a", "b"]),
        (" a , b ", ["a", "b"]),
        ("a,,b,", ["a", "b"]),
        (["a,b", "c"], ["a", "b", "c"]),
        ({"a": 1}, [{"a": 1}]),
        (5, [5]),
        ((1, "2,3"), [1, "2", "3"]),
        ("a;b", ["a;b"]),
    ],
)
def test_split_list(typed, values):
    assert split_list(typed) == values


def test_split_list_can_take_more_than_one_separator():
    assert split_list("a;b, c;;d", ",;") == ["a", "b", "c", "d"]


@pytest.mark.parametrize("typed", ["", " ", ",", " , ,", ["a", ""], ["a", ","], ["a", None]])
def test_split_list_refuses_text_without_a_value(typed):
    with pytest.raises(ConfigurationError, match="is empty; check that the variable"):
        split_list(typed)


#: What takes ids, account names, codes or tags with commas between them, and what is then sent.
COMMA_LISTS = {
    "bluesky profiles": (
        lambda **kw: Bluesky(**kw).profiles("a.test,b.test"),
        {"actors": ["a.test", "b.test"]},
    ),
    "bluesky posts": (
        lambda **kw: Bluesky(**kw).posts(
            "at://did:plc:a/app.bsky.feed.post/1,at://did:plc:a/app.bsky.feed.post/2"
        ),
        {"uris": [f"at://did:plc:a/app.bsky.feed.post/{n}" for n in (1, 2)]},
    ),
    "bluesky tag": (lambda **kw: Bluesky(**kw).search("x", tag="a,b"), {"tag": ["a", "b"]}),
    "hackernews filters": (
        lambda **kw: HackerNews(**kw).search(numeric_filters="points<9, points>1"),
        {"numericFilters": "points<9,points>1"},
    ),
    "mastodon any": (
        lambda **kw: Mastodon("m.test", **kw).hashtag("x", any="a,#b"),
        {"any[]": ["a", "b"]},
    ),
    "mastodon none": (
        lambda **kw: Mastodon("m.test", **kw).hashtag("x", none="a,b"),
        {"none[]": ["a", "b"]},
    ),
    "stackexchange tagged": (
        lambda **kw: StackExchange(**kw).questions(tagged="a,b"),
        {"tagged": "a;b"},
    ),
    "stackexchange semicolons": (
        lambda **kw: StackExchange(**kw).search(tagged="a;b", nottagged=["c;d", "e"]),
        {"tagged": "a;b", "nottagged": "c;d;e"},
    ),
    "pinterest types": (
        lambda **kw: Pinterest("t", **kw).pins(creative_types="IDEA,VIDEO"),
        {"creative_types": ["IDEA", "VIDEO"]},
    ),
    "tumblr tags": (
        lambda **kw: Tumblr("t", **kw).blog("staff").posts(tag="a, b c"),
        {"tag[0]": "a", "tag[1]": "b c"},
    ),
    "x exclude": (
        lambda **kw: X("t", **kw).user(id=1).posts(limit=5, exclude="reposts,replies"),
        {"exclude": "retweets,replies"},
    ),
    "x users": (lambda **kw: X("t", **kw).users("@a,b"), {"usernames": "a,b"}),
    "x users by id": (lambda **kw: X("t", **kw).users(ids="1, 2"), {"ids": "1,2"}),
    "x posts": (lambda **kw: X("t", **kw).posts("1,2"), {"ids": "1,2"}),
    "youtube videos": (
        lambda **kw: YouTube("k", **kw).videos("a,https://youtu.be/b"),
        {"id": "a,b"},
    ),
}


#: The posts of an account, and what is sent to leave out its replies and its reposts.
EXCLUDING = {
    "bluesky": (
        lambda exclude, **kw: Bluesky(**kw).profile("a.test").posts(exclude=exclude),
        {"filter": "posts_no_replies"},
        {"filter": "posts_and_replies_only"},
    ),
    "mastodon": (
        lambda exclude, **kw: Mastodon("m.test", **kw).account(id=1).statuses(exclude=exclude),
        {"exclude_replies": "true"},
        {"exclude_reblogs": "true"},
    ),
    "x": (
        lambda exclude, **kw: X("t", **kw).user(id=1).posts(limit=5, exclude=exclude),
        {"exclude": "replies"},
        {"exclude": "retweets"},
    ),
}


@pytest.mark.parametrize("name", EXCLUDING)
def test_replies_and_reposts_are_excluded_in_the_same_words(name):
    start, *both = EXCLUDING[name]

    def sent(exclude):
        transport = MockTransport([json_response([] if name == "mastodon" else {})])
        start(exclude, transport=transport).collect()
        return dict(transport.requests[0].params)

    everything = sent(None)
    for word, expected in zip(("replies", "reposts"), both, strict=True):
        assert sent(word) == {**everything, **expected}
        assert sent([word]) == sent(word)
    for other in ("reblogs", "retweets", "Replies", ["replies", "quotes"]):
        with pytest.raises(ConfigurationError, match="exclude takes replies and reposts, not"):
            start(other)


def test_bluesky_leaves_out_one_kind_of_post_in_one_request():
    profile = Bluesky().profile("a.test")
    with pytest.raises(ConfigurationError, match=r"not both.*where\(\)"):
        profile.posts(exclude="replies, reposts")
    with pytest.raises(ConfigurationError, match="cannot be combined"):
        profile.posts(exclude="replies", filter="posts_with_media")


@pytest.mark.parametrize(("start", "sent"), COMMA_LISTS.values(), ids=COMMA_LISTS)
def test_ids_codes_and_tags_can_have_commas_between_them(start, sent):
    transport = MockTransport([json_response({})])
    start(transport=transport).collect()
    params = transport.requests[0].params
    assert {name: params.get(name) for name in sent} == sent


@pytest.mark.parametrize(
    ("start", "sent"),
    [
        (lambda client: client.users("a,b"), {"login": ["a", "b"]}),
        (lambda client: client.users(ids="1,2"), {"id": ["1", "2"]}),
        (lambda client: client.games(ids=["1,2", 3]), {"id": ["1", "2", "3"]}),
        (lambda client: client.videos("1,2"), {"id": ["1", "2"]}),
        (lambda client: client.clips("a,b"), {"id": ["a", "b"]}),
        (lambda client: client.streams(language="en,de"), {"language": ["en", "de"]}),
        (lambda client: client.streams(game_id="1,2"), {"game_id": ["1", "2"]}),
        (lambda client: client.streams(user_id="1,2"), {"user_id": ["1", "2"]}),
        (lambda client: client.streams(user_login="a,b"), {"user_login": ["a", "b"]}),
        (lambda client: client.game(id="1").streams(language="en,de"), {"language": ["en", "de"]}),
        # The names of games can have commas in them.
        (lambda client: client.games("Warhammer 40,000"), {"name": ["Warhammer 40,000"]}),
    ],
)
def test_twitch_takes_lists_with_commas(start, sent):
    token = json_response({"access_token": "t", "expires_in": 3600})
    transport = MockTransport([token, json_response({"data": []})])
    start(Twitch("i", "s", transport=transport)).collect()
    params = transport.requests[1].params
    assert {name: params.get(name) for name in sent} == sent


@pytest.mark.parametrize(
    ("start", "sent"),
    [
        (lambda client: client.channels("a,b"), {"slug": ["a", "b"]}),
        (lambda client: client.channels(ids="1,2"), {"broadcaster_user_id": ["1", "2"]}),
        (lambda client: client.users("1,2"), {"id": ["1", "2"]}),
        (lambda client: client.categories(ids="1,2"), {"id": ["1", "2"]}),
        (lambda client: client.livestreams(language="en,de"), {"language_code": ["en", "de"]}),
        (lambda client: client.livestreams(category_id="1,2"), {"category_id": ["1", "2"]}),
        (lambda client: client.livestreams(broadcaster_user_id="1,2"), {"user_id": ["1", "2"]}),
        (
            lambda client: client.category(1).livestreams(language="en,de"),
            {"language_code": ["en", "de"]},
        ),
        # The names of categories can have commas in them.
        (
            lambda client: client.search_categories("Warhammer 40,000"),
            {"name": ["Warhammer 40,000"]},
        ),
    ],
)
def test_kick_takes_lists_with_commas(start, sent):
    token = json_response({"access_token": "t", "expires_in": 3600})
    transport = MockTransport([token, json_response({"data": []})])
    start(Kick("i", "s", transport=transport)).collect()
    params = transport.requests[1].params
    assert {name: params.get(name) for name in sent} == sent


@pytest.mark.parametrize(
    ("start", "paths"),
    [
        (lambda **kw: HackerNews(**kw).items("1,2,2"), ["item/1.json", "item/2.json"]),
        (lambda **kw: StackExchange(**kw).questions("1,2"), ["questions/1;2"]),
        (lambda **kw: StackExchange(**kw).users([1, "2,3;4"]), ["users/1;2;3;4"]),
    ],
)
def test_ids_in_a_path_can_have_commas_between_them(start, paths):
    transport = MockTransport([json_response({}) for _ in paths])
    start(transport=transport).collect()
    assert [r.url.split("/", 4)[4] for r in transport.requests] == paths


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


@pytest.mark.parametrize("word", ["since", "sinse", "start_time", "order", "limit"])
def test_an_argument_that_a_step_does_not_have_is_refused(word):
    with pytest.raises(TypeError, match=f"unexpected keyword argument '{word}'"):
        StackExchange().question(1, **{word: 5})


def test_an_argument_by_position_is_refused_as_a_keyword():
    transport = MockTransport([])
    client = StackExchange(transport=transport)
    with pytest.raises(TypeError, match="positional-only"):
        client.questions(ids=[1, 2])  # ty: ignore[unknown-argument]
    with pytest.raises(TypeError, match="positional-only"):
        Facebook("a-token").as_page(page_id="1")  # ty: ignore[missing-argument, unknown-argument]
    assert transport.requests == []


def test_the_name_of_an_argument_by_position_is_free_for_the_api():
    transport = MockTransport([json_response({"data": []})])
    client = Facebook("a-token", transport=transport)
    client.page("1").edge("ratings", params={"name": "a"}).collect()
    assert transport.requests[0].url.endswith("/1/ratings")
    assert transport.requests[0].params["name"] == "a"


@pytest.mark.parametrize(
    "step",
    [
        lambda client, params: client.search_code("x", params=params),
        lambda client, params: client.repo("a/b").issues(params=params),
        lambda client, params: client.repo("a/b").forks(params=params),
        lambda client, params: client.users(["a"], params=params),
    ],
)
def test_params_are_copied(step):
    transport = MockTransport([json_response([])])
    given = {"order": "asc", "page": 3}
    query = step(GitHub("a-token", transport=transport), given)
    assert given == {"order": "asc", "page": 3}
    given["page"] = 4
    query.collect()
    assert transport.requests[0].params["page"] == "3"


def test_params_can_be_none():
    transport = MockTransport([json_response([])])
    GitHub(transport=transport).repo("a/b").forks(params=None).collect()  # ty: ignore[invalid-argument-type]
    assert transport.requests[0].params == {"sort": "newest", "per_page": "100"}


class Noted:
    def __init__(self) -> None:
        self.notes: list[tuple[object, str, dict[str, object], list[object]]] = []

    def _note_step(
        self, owner: object, name: str, named: dict[str, object], positional: list[object]
    ) -> None:
        self.notes.append((owner, name, named, positional))


class Chain:
    def __init__(self, result: Noted) -> None:
        self.result = result

    def step(self, a, b=2, *rest, c=3, **params):
        """What a step says about itself."""
        return self.result

    def start(self, post, other=None, /, *, c=3, **params):
        return self.result

    async def later(self, a):
        return a


note_steps(Chain)


def test_each_step_is_noted_on_what_it_returns():
    result = Noted()
    chain = Chain(result)
    assert chain.step(1, 5, 6, 7, c=4, d=8) is result
    assert chain.step(a=1) is result
    assert result.notes == [
        (chain, "step", {"a": 1, "b": 5, "c": 4, "d": 8}, [6, 7]),
        (chain, "step", {"a": 1}, []),
    ]
    assert Chain.step.__doc__ == "What a step says about itself."
    assert str(inspect.signature(Chain.step)) == "(self, a, b=2, *rest, c=3, **params)"
    assert inspect.iscoroutinefunction(Chain.later)


def test_an_argument_by_position_is_noted_next_to_a_keyword_with_its_name():
    result = Noted()
    chain = Chain(result)
    chain.start(1, None, c=4, post=2, other=3)
    chain.start(1)
    assert result.notes == [
        (chain, "start", {"c": 4, "post": 2, "other": 3}, [1, None]),
        (chain, "start", {}, [1]),
    ]
