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
    KeywordWarning,
    check_extra_keywords,
    chunks,
    compact,
    epoch,
    handle,
    link_header,
    listify,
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
    "tumblr blog and more": lambda typed, **kw: Tumblr("t", **kw).blog(f"{typed}/x").posts(),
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
    "kick categories": lambda typed, **kw: Kick("i", "s", **kw).categories(typed),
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
    message = "is empty; check that the variable|is not a repository name like|does not name a blog"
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
    assert str(caught.value) == "'https://REDACTED@[half/x' is not a valid URL"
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
        (lambda client: client.categories("Warhammer 40,000"), {"name": ["Warhammer 40,000"]}),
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


def test_an_argument_by_position_is_refused_as_a_keyword():
    transport = MockTransport([])
    client = StackExchange(transport=transport)
    with pytest.raises(
        TypeError, match=r"^questions\(\) takes ids by position, so leave out ids=$"
    ):
        client.questions(ids=[1, 2])
    with pytest.raises(
        TypeError, match=r"^video\(\) takes video by position, so leave out video=$"
    ):
        youtube.video(video="abc")
    with pytest.raises(
        TypeError, match=r"^post\(\) takes blog and id by position, so leave out id=$"
    ):
        tumblr.post("staff", id=1)
    with pytest.raises(TypeError, match="positional-only"):
        facebook.as_page(page_id="1")
    assert transport.requests == []


def test_a_word_close_to_an_argument_by_position_is_warned_about():
    with pytest.warns(
        UserWarning, match=re.escape("sends id=5 to the API as it is; did you mean questions(5)?")
    ):
        stackexchange.questions(id=5)


def test_the_name_of_an_argument_by_position_is_free_for_the_api(recwarn):
    transport = MockTransport([json_response({"data": []})])
    client = Facebook("a-token", transport=transport)
    client.page("1").edge("ratings", name="a").collect()
    assert transport.requests[0].url.endswith("/1/ratings")
    assert transport.requests[0].params["name"] == "a"
    assert not recwarn.list


def test_other_keywords_pass_quietly(recwarn):
    assert Steps().posts(safeSearch="none", max_id="9") == {"safeSearch": "none", "max_id": "9"}
    assert not recwarn.list


NEW_YEAR = datetime(2026, 1, 1, tzinfo=UTC)
bluesky = Bluesky()
facebook = Facebook("a-token")
github = GitHub()
mastodon = Mastodon("https://mastodon.example")
stackexchange = StackExchange()
threads = Threads("a-token")
tumblr = Tumblr("a-key")
twitch = Twitch("an-id", "a-secret")
x = X("a-token")
youtube = YouTube("a-key")


@pytest.mark.parametrize(
    ("step", "word", "value", "meant"),
    [
        (bluesky.search, "start_time", "2030-01-01", "since"),
        (bluesky.search, "ended_at", "2030-01-01", "until"),
        (bluesky.search, "after", NEW_YEAR, "since"),
        (bluesky.search, "before", "2030-01-01", "until"),
        (bluesky.search, "before", 1767225600, "until"),
        (HackerNews().search, "fromdate", 1767225600, "since"),
        (github.repo("a/b").commits, "todate", "2030-01-01", "until"),
        (stackexchange.questions, "published_after", "2030-01-01", "since"),
        (twitch.user(id=1).clips, "start_time", "2030-01-01T00:00:00Z", "since"),
        # Neither the old name of the argument nor quite the API's own.
        (youtube.search, "published_before", "2030-01-01T00:00:00Z", "until"),
        (tumblr.tagged, "todate", 1767225600, "until"),
        # Methods whose own word is another one.
        (twitch.user(id=1).schedule, "since", "2030-01-01", "start_time"),
        (tumblr.post("staff", 1).notes, "until", 1767225600, "before_timestamp"),
        (tumblr.post("staff", 1).notes, "before", 1767225600, "before_timestamp"),
        (stackexchange.user(1).tags, "since", "2030-01-01", "fromdate"),
        (stackexchange.similar, "start_time", "2030-01-01", "since"),
    ],
)
def test_another_platforms_word_for_a_date_is_warned_about(step, word, value, meant):
    given = ("python",) if step.__name__ in ("search", "tagged", "similar") else ()
    options = {word: value}
    message = f"sends {word}={value!r} to the API as it is; did you mean {meant}?"
    with pytest.warns(UserWarning, match=re.escape(message)):
        step(*given, **options)


@pytest.mark.parametrize(
    ("step", "word", "missing"),
    [
        (bluesky.profile("a.example").posts, "since", "date filter"),
        (mastodon.timeline, "since", "date filter"),
        (mastodon.timeline, "before", "date filter"),
        (github.repo("a/b").pulls, "since", "date filter"),
        (stackexchange.sites, "fromdate", "date filter"),
        (twitch.user(id=1).videos, "started_at", "date filter"),
        (youtube.channel("UC1").videos, "publishedAfter", "date filter"),
        # These have the other end of a range.
        (github.repo("a/b").issues, "until", "until"),
        (facebook.post("1").comments, "until", "until"),
        (tumblr.tagged, "after", "since"),
    ],
)
def test_a_date_for_a_step_without_a_date_filter_is_warned_about(step, word, missing):
    given = ("gif",) if step.__name__ == "tagged" else ()
    message = (
        f"{step.__name__}() has no {missing}, so {word}='2030-01-01' is sent to the API as a "
        "parameter"
    )
    with pytest.warns(UserWarning, match=re.escape(message)):
        step(*given, **{word: "2030-01-01"})


def test_the_apis_own_words_for_dates_pass_quietly(recwarn):
    stackexchange.questions(fromdate=1767225600, todate="1767312000")
    stackexchange.user(1).answers(fromdate=1767225600)
    x.search("python", limit=10, start_time="2030-01-01T00:00:00Z", end_time=None)
    twitch.user(id=1).clips(started_at="2030-01-01T00:00:00Z", ended_at="2030-02-01T00:00:00Z")
    youtube.search("python", publishedAfter="2030-01-01T00:00:00+10:00")
    tumblr.blog("staff").posts(before=1767225600, after="1767225600")
    stackexchange.similar("python", fromdate=1767225600)
    # Methods that have no arguments for what their endpoint takes.
    stackexchange.user(1).tags(todate=1767225600)
    facebook.page("1").edge("ratings", since="2030-01-01")
    facebook.page("1").photos(until="yesterday")
    assert not recwarn.list


@pytest.mark.parametrize(
    ("step", "word", "value"),
    [
        (stackexchange.user(1).questions, "fromdate", NEW_YEAR),
        (stackexchange.user(1).questions, "fromdate", "2026-01-01"),
        (tumblr.blog("staff").likes, "after", date(2026, 1, 1)),
        # As the argument it is a date, and to the API it is a time in 1970.
        (stackexchange.user(1).questions, "fromdate", "20260101"),
        (tumblr.blog("staff").likes, "after", "20260101"),
        (twitch.game(id=1).clips, "started_at", NEW_YEAR),
        (twitch.game(id=1).clips, "started_at", "2026-01-01"),
        (youtube.channel("UC1").search, "publishedAfter", NEW_YEAR),
    ],
)
def test_the_apis_own_word_with_a_time_it_cannot_read_is_warned_about(step, word, value):
    # Only the method's own argument turns these into what the API takes.
    message = f"sends {word}={value!r} to the API as it is; did you mean since?"
    with pytest.warns(UserWarning, match=re.escape(message)):
        step(**{word: value})


def test_cursors_and_ids_are_not_taken_for_dates(recwarn):
    twitch.streams(after="eyJiIjp7IkN1cnNvciI6IiJ9fQ")
    twitch.user(id=1).clips(before="eyJiIjp7IkN1cnNvciI6IiJ9fQ")
    github.repo("a/b").issues(after="Y3Vyc29yOnYyOpHOABC")
    facebook.page("1").posts(after="QVFIUmx0")
    mastodon.timeline(since_id="1", min_id=2, max_id="3")
    x.user(id=1).posts(limit=5, since_id=1, until_id=2)
    assert not recwarn.list


def test_the_former_name_of_an_argument_is_warned_about():
    for step in (threads.search("tea").replies, threads.search("tea").conversation):
        with pytest.warns(
            UserWarning,
            match="sends newest_first=False to the API as it is; did you mean order",
        ):
            step(newest_first=False)


def test_an_argument_that_is_gone_is_warned_about():
    status = mastodon.status("1")
    for step, word in (
        (status.replies, "direct"),
        (status.conversation, "direct"),
        (threads.me().replies, "newest_first"),
    ):
        message = (
            f"{step.__name__}() has no {word}, so {word}=False is sent to the API as a parameter"
        )
        with pytest.warns(UserWarning, match=re.escape(message)):
            step(**{word: False})


def test_the_apis_own_words_for_sorting_pass_quietly(recwarn):
    bluesky.search("python", sort="top")
    facebook.post("1").comments(order="reverse_chronological")
    facebook.page("1").edge("ratings", order="chronological", sort="x", direction="asc")
    for step in (github.user("a").repos, github.org("a").repos, github.user("a").starred):
        step(direction="asc")
    repo = github.repo("a/b")
    for step in (repo.issues, repo.pulls, repo.issue_comments):
        step(direction="asc", sort="created")
    github.search_repos("python", sort="stars", order="asc")
    GitHub("a-token").search_code("python", sort="indexed", order="asc")
    mastodon.directory(order="new")
    for start in (stackexchange.question, stackexchange.answer, stackexchange.user):
        start(1, sort="creation", order="asc")
    stackexchange.questions([1], sort="votes", order="asc")
    threads.search("tea").replies(reverse=False)
    threads.search("tea").conversation(reverse=False)
    tumblr.blog("staff").posts(sort="asc")
    twitch.user(id=1).videos(sort="views")
    x.search("python", limit=10, sort_order="relevancy")
    youtube.search("python", order="rating")
    channel = youtube.channel("UC1")
    channel.search("python", order="rating")
    for step in (channel.comments, channel.search().comments, youtube.video("a").comments):
        step(order="relevance")
    # None leaves the parameter out.
    bluesky.search("python", order=None)
    assert not recwarn.list


@pytest.mark.parametrize(
    ("step", "word", "value", "meant"),
    [
        (github.search_repos, "direction", "asc", "order"),
        (github.search_issues, "reverse", True, "order"),
        (github.repo("a/b").issues, "sort_order", "ASC", "order"),
        (stackexchange.questions, "direction", "asc", "order"),
        (stackexchange.questions, "sort_order", "votes", "sort"),
        (threads.search("tea").replies, "sort", "asc", "order"),
        (tumblr.blog("staff").posts, "direction", "desc", "order"),
        (bluesky.search, "order", "top", "sort"),
        (mastodon.directory, "sort_order", "new", "sort"),
        (twitch.user(id=1).videos, "order", "views", "sort"),
        (youtube.search, "sort_order", "rating", "sort"),
    ],
)
def test_another_platforms_word_for_sorting_is_warned_about(step, word, value, meant):
    given = ("python",) if step.__name__.startswith("search") else ()
    message = f"sends {word}={value!r} to the API as it is; did you mean {meant}?"
    with pytest.warns(KeywordWarning, match=re.escape(message)) as caught:
        step(*given, **{word: value})
    assert [warning.filename for warning in caught] == [__file__]


@pytest.mark.parametrize(
    ("step", "word", "value"),
    [
        (bluesky.search, "order", "asc"),
        (bluesky.search, "direction", "asc"),
        (facebook.page("1").posts, "order", "chronological"),
        (github.repo("a/b").forks, "direction", "asc"),
        (github.repo("a/b").commits, "sort", "author-date"),
        (mastodon.timeline, "order", "asc"),
        (threads.me().posts, "reverse", True),
        (youtube.search, "direction", "asc"),
        (youtube.channel("UC1").videos, "order", "date"),
    ],
)
def test_sorting_a_list_that_has_no_such_choice_is_warned_about(step, word, value):
    given = ("python",) if step.__name__.startswith("search") else ()
    message = (
        f"{step.__name__}() has no {word}, so {word}={value!r} is sent to the API as a parameter"
    )
    with pytest.warns(UserWarning, match=re.escape(message)):
        step(*given, **{word: value})


def test_a_warning_about_a_keyword_carries_its_parts():
    class Client:
        def posts(self, *, sort="", **params):
            return params

    check_extra_keywords(Client)
    with pytest.warns(KeywordWarning) as caught:
        Client().posts(sorted="new", limit=1)
    parts = {(one.message.key, one.message.meant) for one in caught}  # ty: ignore[unresolved-attribute]
    assert parts == {("sorted", "sort"), ("limit", None)}


def test_a_clients_own_words_are_its_own_business(recwarn):
    class Elsewhere:
        def events(self, **params):
            return params

        def replies(self, **params):
            return params

        def posts(self, *, since=None, sort=None, **params):
            return params

    check_extra_keywords(Elsewhere)
    assert Elsewhere().events(start_time="2030-01-01") == {"start_time": "2030-01-01"}
    assert Elsewhere().replies(direct=True) == {"direct": True}
    assert Elsewhere().posts(order="new", direction="asc") == {"order": "new", "direction": "asc"}
    assert not recwarn.list
    with pytest.warns(UserWarning, match=r"did you mean since\?"):
        Elsewhere().posts(start_time="2030-01-01")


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


check_extra_keywords(Chain)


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
