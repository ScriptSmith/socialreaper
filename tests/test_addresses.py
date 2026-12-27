"""Web addresses and @handles in place of names and ids."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from socialreaper import (
    Bluesky,
    ConfigurationError,
    GitHub,
    HackerNews,
    Kick,
    Mastodon,
    Pinterest,
    StackExchange,
    Threads,
    Tumblr,
    Twitch,
    X,
    YouTube,
)
from socialreaper.http import Request
from socialreaper.testing import MockTransport, json_response
from socialreaper.util import address, named

TOKEN = {"access_token": "t", "expires_in": 3600}
MASTODON = "https://m.test"
#: What each client needs to be made. The others need nothing.
ARGUMENTS: dict[type, tuple[str, ...]] = {
    Kick: ("i", "s"),
    Mastodon: (MASTODON,),
    Pinterest: ("t",),
    Threads: ("t",),
    Tumblr: ("k",),
    Twitch: ("i", "s"),
    X: ("t",),
    YouTube: ("k",),
}

PAGES = {
    "user": ("/{name}", "/people/{name}/*"),
    "post": ("/{name}/status/{id:d}/*", "old.test/{title}--{id:d}"),
    "comment": ("/post?p={post}&c={id}",),
    "list": ("/*?list={id}",),
    "home": ("{host}/@{name}",),
    "record": ("at://{who}/a.b/{key}",),
    "badge": (),
}


@pytest.mark.parametrize(
    ("kind", "typed", "found"),
    [
        ("user", "https://x.test/ann", {"name": "ann"}),
        ("user", "  HTTP://WWW.X.test/Ann/  ", {"name": "Ann"}),
        ("user", "x.test/ann?s=20#top", {"name": "ann"}),
        ("user", "mobile.y.test/a%20b", {"name": "a b"}),
        ("user", "https://m.x.test/%40ann", {"name": "@ann"}),
        ("user", "https://x.test/people/ann", {"name": "ann"}),
        ("user", "https://x.test/people/ann/likes/2", {"name": "ann"}),
        ("post", "https://x.test/ann/status/12?s=20", {"name": "ann", "id": "12"}),
        ("post", "https://x.test/ann/status/12/photo/1", {"name": "ann", "id": "12"}),
        ("post", "https://x.test/ann/status/-1", {"name": "ann", "id": "-1"}),
        ("post", "https://old.test/a--b--12", {"title": "a--b", "id": "12"}),
        ("comment", "https://x.test/post?p=1&c=a-B_2", {"post": "1", "id": "a-B_2"}),
        ("comment", "https://x.test/post?a=b&p=1&d=e&c=2&f=g#h", {"post": "1", "id": "2"}),
        ("list", "https://x.test?list=1", {"id": "1"}),
        ("list", "https://y.test/a/b?c=d&list=1", {"id": "1"}),
        ("home", "https://m.home.test:8443/@ann", {"host": "m.home.test:8443", "name": "ann"}),
        ("record", "at://did:a:b/a.b/3k", {"who": "did:a:b", "key": "3k"}),
    ],
)
def test_an_address_gives_what_its_pattern_names(kind, typed, found):
    assert address(typed, kind, PAGES, "x.test", "y.test") == found
    assert named(typed, kind, PAGES, "x.test", "y.test") == list(found.values())[-1]


@pytest.mark.parametrize("kind", PAGES)
@pytest.mark.parametrize(
    "typed", ["NASA", "@NASA", 12, "cli/cli", "x.test", "../orgs/acme", "a:b/c", "ann.b"]
)
def test_a_name_or_an_id_is_no_address(kind, typed):
    assert address(typed, kind, PAGES, "x.test") is None
    assert named(typed, kind, PAGES, "x.test") == typed


@pytest.mark.parametrize(
    ("kind", "typed"),
    [
        ("user", "https://x.test"),
        ("user", "https://x.test/ann/status/12"),
        ("user", "https://x.test/ann/likes"),
        ("user", "https://x.test.example/ann"),
        ("user", "https://example.test/x.test/ann"),
        ("user", "https://docs.x.test/ann"),
        ("user", "https://xxtest/ann"),
        ("user", "ftp://x.test/ann"),
        ("post", "https://x.test/ann"),
        ("post", "https://x.test/ann/status/"),
        ("post", "https://x.test/ann/status/twelve"),
        ("post", "https://x.test/old.test/a--12"),
        ("comment", "https://x.test/post?p=1"),
        ("comment", "https://x.test/post?p=1&c="),
        ("comment", "https://x.test/post?p=1&c=2.3"),
        ("comment", "https://x.test/post?p=1&abc=2"),
        ("list", "https://x.test/a"),
        ("home", "at://home.test/@ann"),
        ("record", "https://did/a.b/3k"),
    ],
)
def test_an_address_that_no_pattern_fits_is_refused(kind, typed):
    for take in (address, named):
        with pytest.raises(ConfigurationError, match=f"does not name one {kind}: give "):
            take(typed, kind, PAGES, "x.test")


def test_the_error_has_an_example():
    typed = "https://x.test/a/b"
    for kind, wanted in {
        "user": "an address like https://x.test/{name}",
        "post": "an address like https://x.test/{name}/status/{id}",
        "badge": "its id",
    }.items():
        with pytest.raises(ConfigurationError) as caught:
            named(typed, kind, PAGES, "x.test", "y.test")
        assert str(caught.value) == f"{typed!r} does not name one {kind}: give {wanted}"


def sent(client: type, start: Callable[[Any], Any], **options: Any) -> Request:
    """The first request to the API of the query that ``start`` makes, answered with nothing."""
    login = [json_response(TOKEN)] if client in (Kick, Twitch) else []
    transport = MockTransport([*login, json_response({})])
    query = start(client(*ARGUMENTS.get(client, ()), transport=transport, **options))
    query.skip_errors().collect()
    return transport.requests[-1]


def refused(client: type, start: Callable[[Any], Any], **options: Any) -> str:
    """What is said about an argument that is refused before any request."""
    transport = MockTransport([])
    with pytest.raises(ConfigurationError) as caught:
        start(client(*ARGUMENTS.get(client, ()), transport=transport, **options))
    assert transport.requests == []
    return str(caught.value)


# X


@pytest.mark.parametrize(
    "typed",
    [
        "NASA",
        "@NASA",
        "https://x.com/NASA",
        "https://www.x.com/NASA/",
        "https://twitter.com/NASA?ref_src=twsrc%5Etfw",
        "http://mobile.twitter.com/NASA",
        "x.com/@NASA",
    ],
)
def test_x_profiles(typed):
    assert sent(X, lambda x: x.user(typed)).url.endswith("/users/by/username/NASA")
    assert sent(X, lambda x: x.users([typed, "@ann"])).params["usernames"] == "NASA,ann"


def test_a_number_is_no_username_on_x():
    # 11348282 is the id of one account and could be the username of another.
    for start in (lambda x: x.user(11348282), lambda x: x.users(["NASA", 11348282])):
        assert "11348282 is a number, which could be an id or a username" in refused(X, start)
    assert sent(X, lambda x: x.user("11348282")).url.endswith("/by/username/11348282")
    assert sent(X, lambda x: x.user(id=11348282)).url.endswith("/users/11348282")


@pytest.mark.parametrize(
    "typed",
    [
        123,
        "123",
        "https://x.com/NASA/status/123",
        "https://twitter.com/NASA/status/123?s=20",
        "https://mobile.twitter.com/NASA/statuses/123/",
        "https://x.com/i/web/status/123",
        "https://x.com/i/status/123",
        "https://twitter.com/statuses/123",
        "https://x.com/NASA/status/123/photo/1",
        "https://x.com/status/status/123",
    ],
)
def test_x_posts(typed):
    assert sent(X, lambda x: x.post(typed)).url.endswith("/tweets/123")
    assert sent(X, lambda x: x.posts([typed, 4])).params["ids"] == "123,4"
    for start in (
        lambda x: x.search("eclipse", limit=1, since_id=typed, until_id=typed),
        lambda x: x.user(id=1).posts(limit=1, since_id=typed, until_id=typed),
    ):
        params = sent(X, start).params
        assert str(params["since_id"]) == str(params["until_id"]) == "123"


# GitHub


@pytest.mark.parametrize(
    "typed",
    [
        "python",
        "@python",
        "https://github.com/python",
        "https://www.github.com/python/",
        "github.com/python?tab=repositories",
        "https://github.com/orgs/python/repositories",
    ],
)
def test_github_accounts(typed):
    assert sent(GitHub, lambda g: g.user(typed)).url.endswith("/users/python")
    assert sent(GitHub, lambda g: g.user(typed).repos()).url.endswith("/users/python/repos")
    assert sent(GitHub, lambda g: g.org(typed).repos()).url.endswith("/orgs/python/repos")
    issues = sent(GitHub, lambda g: g.repo("o/r").issues(creator=typed))
    commits = sent(GitHub, lambda g: g.repo("o/r").commits(author=typed))
    assert issues.params["creator"] == commits.params["author"] == "python"


def test_the_author_of_a_commit_can_be_an_email_address():
    request = sent(GitHub, lambda g: g.repo("o/r").commits(author="ann@mail.example.com"))
    assert request.params["author"] == "ann@mail.example.com"


@pytest.mark.parametrize(
    "typed",
    [
        "python/cpython",
        "/python/cpython/",
        "https://github.com/python/cpython",
        "https://github.com/python/cpython.git",
        "http://www.github.com/python/cpython/",
        "github.com/python/cpython?tab=readme-ov-file#readme",
    ],
)
def test_github_repositories(typed):
    assert sent(GitHub, lambda g: g.repo(typed)).url.endswith("/repos/python/cpython")
    # The edges use the name, without a lookup.
    forks = sent(GitHub, lambda g: g.repo(typed).forks())
    assert forks.url.endswith("/repos/python/cpython/forks")


@pytest.mark.parametrize("typed", ["python", "a/b/c"])
def test_what_is_no_name_of_a_repository_on_github_is_refused(typed):
    assert refused(GitHub, lambda g: g.repo(typed)) == (
        f"{typed!r} is not a repository name like 'owner/name', "
        "nor an address like https://github.com/owner/name"
    )


@pytest.mark.parametrize(
    ("base_url", "site"),
    [
        ("https://git.example.com/api/v3", "git.example.com"),
        ("https://www.example.com:8443/api/v3/", "www.example.com"),
        ("https://api.acme.ghe.com", "acme.ghe.com"),
        # A proxy in front of the API leads to github.com.
        ("https://proxy.example.com/github", "github.com"),
    ],
)
def test_github_has_the_pages_of_its_own_api(base_url, site):
    request = sent(GitHub, lambda g: g.repo(f"https://{site}/o/r"), base_url=base_url)
    assert request.url == f"{base_url.rstrip('/')}/repos/o/r"
    request = sent(GitHub, lambda g: g.user(f"https://{site}/ann"), base_url=base_url)
    assert request.url == f"{base_url.rstrip('/')}/users/ann"
    other = "git.example.com" if site == "github.com" else "github.com"
    said = refused(GitHub, lambda g: g.repo(f"https://{other}/o/r"), base_url=base_url)
    assert f"an address like https://{site}/" in said


# Hacker News


@pytest.mark.parametrize(
    "typed",
    [
        8863,
        "8863",
        "https://news.ycombinator.com/item?id=8863",
        "news.ycombinator.com/item?id=8863#8870",
        "https://news.ycombinator.com/item?id=8863&p=2",
    ],
)
def test_hackernews_items(typed):
    assert sent(HackerNews, lambda hn: hn.item(typed)).url.endswith("/item/8863.json")
    assert sent(HackerNews, lambda hn: hn.items([typed])).url.endswith("/item/8863.json")
    assert sent(HackerNews, lambda hn: hn.search(story=typed)).params["tags"] == "story_8863"


@pytest.mark.parametrize(
    "typed",
    [
        "pg",
        "https://news.ycombinator.com/user?id=pg",
        "https://news.ycombinator.com/submitted?id=pg",
        "https://news.ycombinator.com/threads?id=pg&next=1",
    ],
)
def test_hackernews_users(typed):
    assert sent(HackerNews, lambda hn: hn.user(typed)).url.endswith("/user/pg.json")
    assert sent(HackerNews, lambda hn: hn.search(author=typed)).params["tags"] == "author_pg"


# Kick


@pytest.mark.parametrize(
    "typed", ["xqc", "@xqc", "https://kick.com/xqc", "https://www.kick.com/xqc?sort=views"]
)
def test_kick_channels(typed):
    assert sent(Kick, lambda kick: kick.channel(typed)).params["slug"] == "xqc"
    params = sent(Kick, lambda kick: kick.channels([typed, "@xqc", "ann"])).params
    assert params["slug"] == ["xqc", "ann"]


# Mastodon


@pytest.mark.parametrize(
    ("typed", "acct"),
    [
        ("ann", "ann"),
        ("@Ann@M.Test", "Ann"),
        ("@ann@host.test", "ann@host.test"),
        ("ann@host.test", "ann@host.test"),
        ("https://m.test/@ann", "ann"),
        ("HTTPS://M.test/@ann/", "ann"),
        ("m.test/@ann?page=2", "ann"),
        ("https://m.test/%40ann", "ann"),
        ("https://m.test/users/ann", "ann"),
        ("https://m.test/@ann@host.test", "ann@host.test"),
        ("host.test/@ann", "ann@host.test"),
        ("https://host.test/users/ann", "ann@host.test"),
        # What a server's name starts with is a part of it.
        ("https://www.host.test/@ann", "ann@www.host.test"),
        ("m.host.test/@ann", "ann@m.host.test"),
        ("https://test/@ann", "ann@test"),
    ],
)
def test_mastodon_accounts(typed, acct):
    for start in (lambda m: m.account(typed), lambda m: m.accounts([typed])):
        assert sent(Mastodon, start).params == {"acct": acct}


@pytest.mark.parametrize(
    ("typed", "id"),
    [
        ("112", "112"),
        ("https://m.test/@ann/112", "112"),
        ("m.test/@ann/112", "112"),
        ("HTTPS://M.test/@ann@host.test/112/favourites", "112"),
        ("https://m.test/deck/@ann/112", "112"),
        ("https://m.test/users/ann/statuses/112/activity", "112"),
        ("https://m.test/ap/users/7/statuses/112", "112"),
        ("https://m.test/@ann/statuses/01M9KA830PTCXNJWYDS8JHKPEN", "01M9KA830PTCXNJWYDS8JHKPEN"),
    ],
)
def test_mastodon_statuses(typed, id):
    request = sent(Mastodon, lambda m: m.status(typed))
    assert request.url == f"https://m.test/api/v1/statuses/{id}"


@pytest.mark.parametrize(
    ("typed", "asked"),
    [
        ("https://host.test/@ann/112", "https://host.test/@ann/112"),
        ("www.m.test/@ann/112", "https://www.m.test/@ann/112"),
        # Other software has statuses at other paths.
        ("host.test/notice/AbCdEf", "https://host.test/notice/AbCdEf"),
    ],
)
def test_mastodon_statuses_on_another_server(typed, asked):
    request = sent(Mastodon, lambda m: m.status(typed), access_token="t")
    assert (request.url, request.params["q"]) == ("https://m.test/api/v2/search", asked)
    said = refused(Mastodon, lambda m: m.status(typed))
    assert said.startswith(f"{typed} is on another server")


# Pinterest


@pytest.mark.parametrize(
    "typed",
    [
        "664281013778109217",
        "https://www.pinterest.com/pin/664281013778109217/",
        "https://pinterest.co.uk/pin/664281013778109217",
        "https://de.pinterest.com/pin/blue-nails-in-2026--664281013778109217/?lp=true",
        "https://www.pinterest.com.au/pin/664281013778109217/sent/?invite_code=x",
        "pinterest.ca/pin/664281013778109217",
    ],
)
def test_pinterest_pins(typed):
    request = sent(Pinterest, lambda pinterest: pinterest.pin(typed))
    assert request.url.endswith("/pins/664281013778109217")


# Stack Exchange


SE_IDS = {
    "question": [
        11227809,
        "11227809",
        "https://stackoverflow.com/questions/11227809/why-is-a-sorted-array-faster",
        "https://www.stackoverflow.com/questions/11227809/",
        "http://stackoverflow.com/q/11227809/1766338",
        "stackoverflow.com/questions/11227809?noredirect=1#comment1_11227809",
        "https://stackoverflow.com/questions/11227809/why-is/11227902#11227902",
    ],
    "answer": [
        "https://stackoverflow.com/a/11227809",
        "https://stackoverflow.com/a/11227809/1766338",
        "https://stackoverflow.com/questions/1/why-is/11227809#11227809",
    ],
    "user": [
        "https://stackoverflow.com/users/11227809/ann",
        "https://stackoverflow.com/users/11227809?tab=profile",
    ],
}


@pytest.mark.parametrize(
    ("kind", "typed"), [(kind, typed) for kind, ids in SE_IDS.items() for typed in ids]
)
def test_stackexchange_ids(kind, typed):
    one = sent(StackExchange, lambda se: getattr(se, kind)(typed))
    several = sent(StackExchange, lambda se: getattr(se, f"{kind}s")([typed, 2]))
    edge = sent(StackExchange, lambda se: getattr(se, kind)(typed).comments())
    assert one.url.endswith(f"/{kind}s/11227809")
    assert several.url.endswith(f"/{kind}s/11227809;2")
    assert edge.url.endswith(f"/{kind}s/11227809/comments")


def test_stackexchange_searches_by_the_address_of_a_user():
    typed = "https://stackoverflow.com/users/22656/ann"
    assert sent(StackExchange, lambda se: se.search(user=typed)).params["user"] == "22656"
    assert sent(StackExchange, lambda se: se.search(user=22656)).params["user"] == "22656"


def test_the_community_user_of_stackexchange_has_a_negative_id():
    typed = "https://stackoverflow.com/users/-1/community"
    assert sent(StackExchange, lambda se: se.user(typed)).url.endswith("/users/-1")


@pytest.mark.parametrize(
    ("site", "host"),
    [
        ("superuser", "superuser.com"),
        ("superuser.com", "superuser.com"),
        ("math", "math.stackexchange.com"),
        ("math.stackexchange.com", "math.stackexchange.com"),
        ("math.meta", "math.meta.stackexchange.com"),
        ("meta", "meta.stackexchange.com"),
        ("meta.stackexchange", "meta.stackexchange.com"),
        ("meta.stackoverflow", "meta.stackoverflow.com"),
        ("pt.stackoverflow", "pt.stackoverflow.com"),
        ("mathoverflow.net", "mathoverflow.net"),
        ("mathoverflow", "mathoverflow.net"),
    ],
)
def test_the_address_of_a_question_has_to_be_on_the_site_that_is_asked(site, host):
    typed = f"https://{host}/questions/5/a-title"
    for start, options in (
        (lambda se: se.question(typed), {"site": site}),
        (lambda se: se.question(typed, site=site), {}),
    ):
        request = sent(StackExchange, start, **options)
        assert (request.url.rsplit("/", 1)[1], request.params["site"]) == ("5", site)
    said = (
        f"{typed!r} does not name one question: "
        "give an address like https://stackoverflow.com/questions/{id}"
    )
    assert refused(StackExchange, lambda se: se.question(typed)) == said
    assert refused(StackExchange, lambda se: se.questions([1, typed])) == said


# Threads


@pytest.mark.parametrize(
    "typed",
    [
        "natgeo",
        "@natgeo",
        "https://www.threads.com/@natgeo",
        "https://www.threads.net/@natgeo?hl=en",
        "threads.com/@natgeo/",
    ],
)
def test_threads_profiles(typed):
    profile = sent(Threads, lambda threads: threads.profile(typed))
    posts = sent(Threads, lambda threads: threads.profile(typed).posts())
    search = sent(Threads, lambda threads: threads.search("x", author=typed))
    assert profile.params["username"] == posts.params["username"] == "natgeo"
    assert search.params["author_username"] == "natgeo"


# Tumblr


@pytest.mark.parametrize(
    ("typed", "name"),
    [
        ("staff", "staff"),
        (" @staff ", "staff"),
        ("t:0aY0xL2Fi1OFJg4YxpmegQ", "t:0aY0xL2Fi1OFJg4YxpmegQ"),
        ("https://www.tumblr.com/staff", "staff"),
        ("HTTPS://WWW.Tumblr.com/staff/", "staff"),
        ("www.tumblr.com/@staff?source=share", "staff"),
        ("https://www.tumblr.com/blog/staff", "staff"),
        ("https://www.tumblr.com/blog/view/staff", "staff"),
        ("staff.tumblr.com", "staff.tumblr.com"),
        ("https://staff.tumblr.com/", "staff.tumblr.com"),
        # What the host starts with is a part of it.
        ("www.example.org", "www.example.org"),
        ("https://www.example.org/", "www.example.org"),
    ],
)
def test_tumblr_blogs(typed, name):
    for start in (lambda t: t.blog(typed), lambda t: t.blogs([typed])):
        assert sent(Tumblr, start).url == f"https://api.tumblr.com/v2/blog/{name}/info"
    request = sent(Tumblr, lambda t: t.post(typed, 123))
    assert request.url == f"https://api.tumblr.com/v2/blog/{name}/posts"


@pytest.mark.parametrize(
    "typed",
    [
        123,
        "123",
        "https://www.tumblr.com/staff/123",
        "www.tumblr.com/@staff/123/a-post?source=share",
        "https://www.tumblr.com/blog/view/staff/123",
        "https://staff.tumblr.com/post/123/a-post#notes",
        "https://staff.tumblr.com/123/a-post",
        "https://www.example.org/post/123",
    ],
)
def test_tumblr_posts(typed):
    assert str(sent(Tumblr, lambda t: t.post("staff", typed)).params["id"]) == "123"
    notes = sent(Tumblr, lambda t: t.post("staff", typed).notes())
    assert notes.params["id"] == "123"


# Twitch


@pytest.mark.parametrize(
    "typed",
    [
        "twitchdev",
        "@twitchdev",
        "https://www.twitch.tv/twitchdev",
        "https://m.twitch.tv/twitchdev?sr=a",
        "twitch.tv/twitchdev/",
    ],
)
def test_twitch_channels(typed):
    assert sent(Twitch, lambda tw: tw.user(typed)).params["login"] == "twitchdev"
    params = sent(Twitch, lambda tw: tw.users([typed, "@twitchdev"])).params
    assert params["login"] == ["twitchdev"]
    streams = sent(Twitch, lambda tw: tw.streams(user_login=[typed, "ann"]))
    assert streams.params["user_login"] == ["twitchdev", "ann"]


@pytest.mark.parametrize(
    "typed",
    [
        "1536751224",
        "https://www.twitch.tv/videos/1536751224?t=1h2m3s",
        "https://m.twitch.tv/videos/1536751224",
        "https://www.twitch.tv/northernlion/video/1536751224",
        "https://www.twitch.tv/northernlion/v/1536751224",
    ],
)
def test_twitch_videos(typed):
    assert sent(Twitch, lambda tw: tw.video(typed)).params["id"] == "1536751224"
    assert sent(Twitch, lambda tw: tw.videos([typed])).params["id"] == ["1536751224"]


@pytest.mark.parametrize(
    "typed",
    [
        "Faint-Light_1",
        "https://clips.twitch.tv/Faint-Light_1",
        "https://clips.twitch.tv/embed?clip=Faint-Light_1&parent=example.com",
        "https://www.twitch.tv/ann/clip/Faint-Light_1?filter=clips",
        "https://m.twitch.tv/clip/Faint-Light_1",
    ],
)
def test_twitch_clips(typed):
    assert sent(Twitch, lambda tw: tw.clip(typed)).params["id"] == "Faint-Light_1"
    assert sent(Twitch, lambda tw: tw.clips([typed])).params["id"] == ["Faint-Light_1"]


def test_twitch_teams():
    for typed in ("livecoders", "https://www.twitch.tv/team/livecoders"):
        params = sent(Twitch, lambda tw, typed=typed: tw.team(typed)).params
        assert params["name"] == "livecoders"


def test_the_name_of_a_game_on_twitch_can_look_like_an_address():
    assert sent(Twitch, lambda tw: tw.game("Vs.Mode/2")).params["name"] == "Vs.Mode/2"


# YouTube

CHANNEL = "UC16niRr50-MSBwiO3YDb3RA"
YOUTUBE: dict[str, Callable[[Any, str], Any]] = {
    "channel": lambda youtube, typed: youtube.channel(typed),
    "video": lambda youtube, typed: youtube.video(typed),
    "videos": lambda youtube, typed: youtube.videos([typed]),
    "playlist": lambda youtube, typed: youtube.playlist(typed),
    "comment thread": lambda youtube, typed: youtube.comment_thread(typed),
}


@pytest.mark.parametrize(
    ("kind", "typed", "name", "value"),
    [
        ("channel", f"https://www.youtube.com/channel/{CHANNEL}/videos", "id", CHANNEL),
        ("channel", f"https://studio.youtube.com/channel/{CHANNEL}", "id", CHANNEL),
        ("channel", "https://m.youtube.com/@BBCNews?si=a", "forHandle", "@BBCNews"),
        ("channel", "https://www.youtube.com/%40BBCNews/videos", "forHandle", "@BBCNews"),
        ("channel", "youtube.com/user/bbcnews", "forUsername", "bbcnews"),
        ("video", "https://www.youtube.com/watch?v=v-1&t=10s", "id", "v-1"),
        ("video", "HTTPS://YouTube.com/watch?app=desktop&v=v-1", "id", "v-1"),
        ("video", "youtube.com/watch?v=v-1", "id", "v-1"),
        ("video", "https://music.youtube.com/watch?v=v-1&list=PL1", "id", "v-1"),
        ("video", "https://www.youtubekids.com/watch?v=v-1", "id", "v-1"),
        ("video", "https://www.youtube-nocookie.com/embed/v-1?rel=0", "id", "v-1"),
        ("video", "https://www.youtubeeducation.com/embed/v-1", "id", "v-1"),
        ("video", "https://youtu.be/v-1?si=abc", "id", "v-1"),
        ("video", "youtu.be/v-1", "id", "v-1"),
        ("video", "https://www.youtube.com/live/v-1?feature=share", "id", "v-1"),
        ("videos", "https://m.youtube.com/shorts/v-1", "id", "v-1"),
        ("playlist", "https://www.youtube.com/playlist?list=PL1", "id", "PL1"),
        ("playlist", "https://music.youtube.com/playlist?list=PL1", "id", "PL1"),
        ("playlist", "https://www.youtube.com/watch?v=v-1&list=PL1&index=2", "id", "PL1"),
        ("playlist", "https://youtu.be/v-1?list=PL1", "id", "PL1"),
        ("comment thread", "Ugz_1", "id", "Ugz_1"),
        ("comment thread", "https://www.youtube.com/watch?v=v-1&lc=Ugz_1", "id", "Ugz_1"),
    ],
)
def test_youtube(kind, typed, name, value):
    assert sent(YouTube, lambda youtube: YOUTUBE[kind](youtube, typed)).params[name] == value


def test_a_comment_thread_on_youtube_known_by_its_address_is_not_looked_up():
    typed = "https://www.youtube.com/watch?v=v-1&lc=Ugz_1"
    request = sent(YouTube, lambda youtube: youtube.comment_thread(typed).replies())
    assert request.params["parentId"] == "Ugz_1"


# Bluesky

#: Each argument for an account, with the parameter it goes into.
BLUESKY_ACCOUNTS: dict[str, tuple[Callable[[Any, str], Any], str]] = {
    "profile": (lambda bluesky, typed: bluesky.profile(typed), "actor"),
    "profiles": (lambda bluesky, typed: bluesky.profiles([typed]), "actors"),
    "author": (lambda bluesky, typed: bluesky.search("x", author=typed), "author"),
    "mentions": (lambda bluesky, typed: bluesky.search("x", mentions=typed), "mentions"),
}
#: What an account makes: its path after that of the account, its collection and a step from it.
BLUESKY_RECORDS = {
    "post": ("post/3k", "app.bsky.feed.post", "likes"),
    "feed": ("feed/hot", "app.bsky.feed.generator", "posts"),
    "list": ("lists/3k", "app.bsky.graph.list", "members"),
}


@pytest.mark.parametrize("argument", BLUESKY_ACCOUNTS)
@pytest.mark.parametrize(
    "typed",
    [
        "a.example",
        "@a.example",
        "https://bsky.app/profile/a.example",
        "bsky.app/profile/a.example?ref=b",
        # Other apps for Bluesky, on their own sites.
        "https://deer.social/profile/a.example",
        "https://app.test:8080/profile/a.example/",
        "at://a.example",
        "at://a.example/app.bsky.actor.profile/self",
    ],
)
def test_bluesky_accounts(argument, typed):
    start, name = BLUESKY_ACCOUNTS[argument]
    assert sent(Bluesky, lambda bluesky: start(bluesky, typed)).params[name] in (
        "a.example",
        ["a.example"],
    )


@pytest.mark.parametrize("kind", BLUESKY_RECORDS)
@pytest.mark.parametrize("site", ["https://bsky.app", "https://deer.social", "app.test"])
def test_bluesky_records_on_any_site(kind, site):
    path, collection, step = BLUESKY_RECORDS[kind]
    typed = f"{site}/profile/did:plc:a/{path}"
    request = sent(Bluesky, lambda bluesky: getattr(getattr(bluesky, kind)(typed), step)())
    assert f"at://did:plc:a/{collection}/{path.partition('/')[2]}" in request.params.values()


# What is refused

#: The client, what is wanted, an example of its address, what takes one, and
#: addresses that name something else.
REFUSED: list[tuple[type, str, str, list[Callable[[Any, Any], Any]], list[str]]] = [
    (
        X,
        "user",
        "https://x.com/{username}",
        [lambda x, typed: x.user(typed), lambda x, typed: x.users([typed])],
        [
            "https://x.com/",
            "https://x.com/NASA/status/1",
            "https://x.com/NASA/media",
            "https://x.com/i/user/11348282",
            "https://x.com/hashtag/NASA",
            "https://github.com/NASA",
            "https://notx.com/NASA",
        ],
    ),
    (
        X,
        "post",
        "https://x.com/{username}/status/{id}",
        [
            lambda x, typed: x.post(typed),
            lambda x, typed: x.posts([typed]),
            lambda x, typed: x.search("eclipse", limit=1, since_id=typed),
        ],
        ["https://x.com/NASA", "https://x.com/NASA/status/", "https://example.com/NASA/status/1"],
    ),
    (
        GitHub,
        "account",
        "https://github.com/{login}",
        [lambda github, typed: github.user(typed), lambda github, typed: github.org(typed)],
        [
            "https://github.com",
            "https://github.com/python/cpython",
            "https://gitlab.com/python",
            "https://docs.github.com/python",
        ],
    ),
    (
        GitHub,
        "repository",
        "https://github.com/{owner}/{name}",
        [lambda github, typed: github.repo(typed)],
        [
            "https://github.com/python",
            "https://github.com/python/cpython/issues",
            "https://github.com/python/cpython/issues/5",
            "https://github.com/python/cpython/tree/main",
            "https://github.com/orgs/python/repositories",
            "https://gitlab.com/python/cpython",
        ],
    ),
    (
        HackerNews,
        "item",
        "https://news.ycombinator.com/item?id={id}",
        [lambda hn, typed: hn.item(typed), lambda hn, typed: hn.items([typed])],
        [
            "https://news.ycombinator.com/user?id=pg",
            "https://news.ycombinator.com/item",
            "https://example.com/item?id=1",
        ],
    ),
    (
        HackerNews,
        "user",
        "https://news.ycombinator.com/user?id={name}",
        [lambda hn, typed: hn.user(typed)],
        [
            "https://news.ycombinator.com/item?id=1",
            "https://news.ycombinator.com/user",
            "https://example.com/user?id=pg",
        ],
    ),
    (
        Kick,
        "channel",
        "https://kick.com/{slug}",
        [lambda kick, typed: kick.channel(typed)],
        [
            "https://kick.com",
            "https://kick.com/xqc/videos/01a0251f-ef48-702d-9289-d66922da0e84",
            "https://kick.com/category/chess",
            "https://twitch.tv/xqc",
        ],
    ),
    (
        Kick,
        "user",
        "",
        [lambda kick, typed: kick.user(typed), lambda kick, typed: kick.users([typed])],
        ["https://kick.com/xqc"],
    ),
    (
        Kick,
        "category",
        "",
        [lambda kick, typed: kick.category(typed)],
        ["https://kick.com/category/chess"],
    ),
    (
        Mastodon,
        "account",
        "https://{host}/@{name}",
        [lambda m, typed: m.account(typed), lambda m, typed: m.accounts([typed])],
        [
            "https://m.test",
            "https://m.test/about",
            "https://m.test/@ann/112",
            "https://m.test/@ann/media",
            "https://host.test/users/ann/statuses/112",
            "m.test/@ann/112",
            "ftp://m.test/@ann",
        ],
    ),
    (
        Mastodon,
        "status",
        "https://m.test/@{name}/{id}",
        [lambda m, typed: m.status(typed)],
        ["https://m.test/@ann", "https://m.test/@ann/media", "m.test/@ann/tagged/112"],
    ),
    (
        Pinterest,
        "pin",
        "https://pinterest.com/pin/{id}",
        [lambda pinterest, typed: pinterest.pin(typed)],
        [
            "https://www.pinterest.com/ann/recipes/",
            "https://www.pinterest.com/pin/",
            "https://notpinterest.com/pin/1",
            "https://pin.it/4AbCdEf",
        ],
    ),
    (
        Pinterest,
        "board",
        "",
        [lambda pinterest, typed: pinterest.board(typed)],
        ["https://www.pinterest.com/ann/recipes/"],
    ),
    (
        StackExchange,
        "question",
        "https://stackoverflow.com/questions/{id}",
        [lambda se, typed: se.question(typed), lambda se, typed: se.questions([1, typed])],
        [
            "https://stackoverflow.com/a/1",
            "https://stackoverflow.com/users/1",
            "https://stackoverflow.com/questions/tagged/python",
            "https://stackoverflow.com",
            "https://superuser.com/questions/1",
        ],
    ),
    (
        StackExchange,
        "answer",
        "https://stackoverflow.com/a/{id}",
        [lambda se, typed: se.answer(typed)],
        [
            "https://stackoverflow.com/questions/1/a-title",
            "https://stackoverflow.com/questions/1/2026",
            "https://stackoverflow.com/q/1",
        ],
    ),
    (
        StackExchange,
        "user",
        "https://stackoverflow.com/users/{id}",
        [lambda se, typed: se.user(typed), lambda se, typed: se.search(user=typed)],
        ["https://stackoverflow.com/users", "https://stackoverflow.com/questions/1"],
    ),
    (
        Threads,
        "profile",
        "https://threads.com/@{username}",
        [lambda threads, typed: threads.profile(typed)],
        [
            "https://www.threads.com/@meta/post/DDzbnVKx57R",
            "https://www.threads.com/t/DDzbnVKx57R",
            "https://www.threads.com/search",
            "https://www.instagram.com/@natgeo",
        ],
    ),
    (
        Tumblr,
        "blog",
        "https://tumblr.com/{name}",
        [
            lambda tumblr, typed: tumblr.blog(typed),
            lambda tumblr, typed: tumblr.blogs([typed]),
            lambda tumblr, typed: tumblr.post(typed, 123),
        ],
        [
            "https://www.tumblr.com/staff/123/a-post",
            "https://www.tumblr.com/blog/view/staff/123",
            "https://www.tumblr.com/staff/archive",
            "https://www.tumblr.com/tagged/cats",
            "https://staff.tumblr.com/post/123/a-post",
            "www.example.org/post/123",
        ],
    ),
    (
        Tumblr,
        "post",
        "https://tumblr.com/{name}/{id}",
        [lambda tumblr, typed: tumblr.post("staff", typed)],
        [
            "https://www.tumblr.com/staff",
            "https://www.tumblr.com/staff/archive",
            "https://staff.tumblr.com/",
            "https://staff.tumblr.com/tagged/2026",
        ],
    ),
    (
        Twitch,
        "user",
        "https://twitch.tv/{login}",
        [lambda tw, typed: tw.user(typed), lambda tw, typed: tw.streams(user_login=typed)],
        [
            "https://www.twitch.tv",
            "https://www.twitch.tv/twitchdev/clip/FaintLightGullWholeWheat",
            "https://www.twitch.tv/directory/category/chess",
            "https://www.twitch.tv/videos/1536751224",
            "https://clips.twitch.tv/FaintLightGullWholeWheat",
            "https://kick.com/twitchdev",
        ],
    ),
    (
        Twitch,
        "video",
        "https://twitch.tv/videos/{id}",
        [lambda tw, typed: tw.video(typed), lambda tw, typed: tw.videos([typed])],
        [
            "https://www.twitch.tv/ann",
            "https://www.twitch.tv/ann/videos",
            "https://clips.twitch.tv/FaintLight",
        ],
    ),
    (
        Twitch,
        "clip",
        "https://twitch.tv/{login}/clip/{id}",
        [lambda tw, typed: tw.clip(typed), lambda tw, typed: tw.clips([typed])],
        [
            "https://www.twitch.tv/ann",
            "https://clips.twitch.tv/",
            "https://example.com/ann/clip/FaintLight",
        ],
    ),
    (
        Twitch,
        "team",
        "https://twitch.tv/team/{name}",
        [lambda tw, typed: tw.team(typed)],
        ["https://www.twitch.tv/livecoders"],
    ),
    (
        YouTube,
        "channel",
        "https://youtube.com/@{handle}",
        [YOUTUBE["channel"]],
        [
            "https://www.youtube.com/watch?v=v-1",
            "https://youtu.be/v-1",
            # Custom addresses have no lookup in the API.
            "https://www.youtube.com/c/SomeName",
            "https://notyoutube.com/@BBCNews",
            "evil.example/user/bbcnews",
        ],
    ),
    (
        YouTube,
        "video",
        "https://youtube.com/watch?v={id}",
        [YOUTUBE["video"], YOUTUBE["videos"]],
        [
            "https://www.youtube.com/@BBCNews",
            "https://www.youtube.com/feed/trending",
            "https://youtu.be",
            "https://youtube.com.evil.example/watch?v=v-1",
            "https://youtube.com@evil.example/watch?v=v-1",
            "https://evil.example/youtube.com/embed/v-1",
        ],
    ),
    (
        YouTube,
        "playlist",
        "https://youtube.com/playlist?list={id}",
        [YOUTUBE["playlist"]],
        ["https://www.youtube.com/watch?v=v-1", "https://evil.example/playlist?list=PL1"],
    ),
    (
        YouTube,
        "comment thread",
        "https://youtube.com/watch?v={video}&lc={id}",
        [YOUTUBE["comment thread"]],
        [
            "https://www.youtube.com/watch?v=v-1",
            # A reply has the id of its thread in front of its own.
            "https://www.youtube.com/watch?v=v-1&lc=Ugz_1.9a",
        ],
    ),
    (
        Bluesky,
        "account",
        "https://bsky.app/profile/{handle}",
        [start for start, _ in BLUESKY_ACCOUNTS.values()],
        [
            "https://bsky.app",
            "https://bsky.app/search?q=a",
            "https://bsky.app/profile",
            "https://bsky.app/profile/a.example/post/3k",
            "https://deer.social/profile/a.example/feed/hot/liked-by",
            "https://bsky.app/profile/a.example/lists/3k",
            "https://bsky.app/profile/a.example/followers",
            "https://x.com/NASA",
            "at://did:plc:a/app.bsky.feed.post/3k",
        ],
    ),
    (
        Bluesky,
        "post",
        "https://bsky.app/profile/{handle}/post/{key}",
        [lambda bluesky, typed: bluesky.post(typed), lambda bluesky, typed: bluesky.posts([typed])],
        [
            "https://bsky.app/profile/a.example",
            "https://bsky.app/profile/a.example/feed/hot",
            "at://did:plc:a/app.bsky.graph.list/3k",
        ],
    ),
]


@pytest.mark.parametrize(
    ("client", "kind", "example", "starts", "typed"),
    [
        pytest.param(*case, typed, id=f"{case[0].__name__}-{case[1]}-{typed}")
        for *case, addresses in REFUSED
        for typed in addresses
    ],
)
def test_the_address_of_something_else_is_refused(client, kind, example, starts, typed):
    wanted = f"an address like {example}" if example else "its id"
    for start in starts:
        said = refused(client, lambda made, start=start: start(made, typed))
        assert said == f"{typed!r} does not name one {kind}: give {wanted}"


def test_the_address_of_a_clip_is_no_channel_on_kick():
    typed = "https://kick.com/xqc?clip=clip_01GYXVB5Y8"
    said = refused(Kick, lambda kick: kick.channel(typed))
    assert said == f"{typed!r} is the address of a clip: give the channel's slug"
