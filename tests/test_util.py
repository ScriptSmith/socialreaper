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
    link_header,
    listify,
    rfc3339,
    segment,
    segments,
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
    text = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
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
        (stackexchange.similar, "since", "2030-01-01", "fromdate"),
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
    # Methods that have no arguments for what their endpoint takes.
    stackexchange.similar("python", fromdate=1767225600)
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
    github.repo("a/b").issues(direction="asc")
    mastodon.directory(order="new")
    threads.search("tea").replies(reverse=False)
    tumblr.blog("staff").posts(sort="asc")
    x.search("python", limit=10, sort_order="relevancy")
    youtube.search("python", order="rating")
    assert not recwarn.list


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

        def posts(self, *, since=None, **params):
            return params

    check_extra_keywords(Elsewhere)
    assert Elsewhere().events(start_time="2030-01-01") == {"start_time": "2030-01-01"}
    assert Elsewhere().replies(direct=True) == {"direct": True}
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
