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
    Pinterest,
    StackExchange,
    Threads,
    Twitch,
    X,
    YouTube,
)
from socialreaper.http import Request
from socialreaper.testing import MockTransport, json_response
from socialreaper.util import address

TOKEN = {"access_token": "t", "expires_in": 3600}


@pytest.mark.parametrize(
    ("typed", "host", "parts"),
    [
        ("https://x.com/NASA", "x.com", ("NASA",)),
        ("  HTTP://WWW.X.com/NASA/  ", "x.com", ("NASA",)),
        ("x.com/NASA/status/1?s=20#top", "x.com", ("NASA", "status", "1")),
        ("mobile.twitter.com/a%20b", "twitter.com", ("a b",)),
        ("https://m.twitter.com:443//NASA//", "twitter.com", ("NASA",)),
        ("https://ann:secret@x.com/NASA", "x.com", ("NASA",)),
        ("https://x.com", "x.com", ()),
        # Nothing on another site is found.
        ("https://x.com.example/NASA", "x.com.example", ()),
        ("https://example.com/x.com/NASA", "example.com", ()),
        ("ftp://x.com/NASA", "x.com", ()),
    ],
)
def test_an_address_is_taken_apart(typed, host, parts):
    found = address(typed, "x.com", "twitter.com")
    assert found is not None
    assert (found.host, found.parts) == (host, parts)


@pytest.mark.parametrize(
    "typed", ["NASA", "@NASA", 12, "", "cli/cli", "x.com", "../orgs/acme", "a:b/c", "ann.b"]
)
def test_a_name_or_an_id_is_no_address(typed):
    assert address(typed, "x.com") is None


def test_an_address_has_its_query_and_fragment():
    found = address("https://news.test/item?id=1&p=#2")
    assert found is not None
    assert (dict(found.query), found.fragment) == ({"id": "1"}, "2")


def test_without_hosts_any_site_will_do():
    found = address("https://www.anything.test/a")
    assert found is not None
    assert (found.host, found.parts) == ("anything.test", ("a",))


def sent(client: type, start: Callable[[Any], Any], *arguments: str, **options: Any) -> Request:
    """The first request to the API of the query that ``start`` makes, answered with nothing."""
    login = [json_response(TOKEN)] if client in (Kick, Twitch) else []
    transport = MockTransport([*login, json_response({})])
    query = start(client(*arguments, transport=transport, **options))
    query.skip_errors().collect()
    return transport.requests[-1]


def refused(client: type, start: Callable[[Any], Any], *arguments: str, **options: Any) -> str:
    """What is said about an argument that is refused before any request."""
    transport = MockTransport([])
    with pytest.raises(ConfigurationError) as caught:
        start(client(*arguments, transport=transport, **options))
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
        "http://mobile.twitter.com/NASA/with_replies",
        "x.com/@NASA/media",
    ],
)
def test_x_profiles(typed):
    assert sent(X, lambda x: x.user(typed), "t").url.endswith("/users/by/username/NASA")
    assert sent(X, lambda x: x.users([typed, "@ann"]), "t").params["usernames"] == "NASA,ann"


@pytest.mark.parametrize(
    "typed",
    [
        "https://x.com/",
        "https://x.com/NASA/status/1",
        "https://x.com/i/user/11348282",
        "https://x.com/Explore",
        "https://x.com/search?q=NASA",
        "https://x.com/hashtag/NASA",
        "https://github.com/NASA",
        "https://notx.com/NASA",
    ],
)
def test_what_is_no_profile_on_x_is_refused(typed):
    for start in (lambda x: x.user(typed), lambda x: x.users([typed])):
        said = refused(X, start, "t")
        assert said == (
            f"{typed!r} is not the address of a profile on X: "
            "give a username, or an address like https://x.com/username"
        )


def test_a_number_is_no_username_on_x():
    # 11348282 is the id of one account and could be the username of another.
    for start in (lambda x: x.user(11348282), lambda x: x.users(["NASA", 11348282])):
        assert "11348282 is a number, which could be an id or a username" in refused(X, start, "t")
    assert sent(X, lambda x: x.user("11348282"), "t").url.endswith("/by/username/11348282")
    assert sent(X, lambda x: x.user(id=11348282), "t").url.endswith("/users/11348282")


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
    assert sent(X, lambda x: x.post(typed), "t").url.endswith("/tweets/123")
    assert sent(X, lambda x: x.posts([typed, 4]), "t").params["ids"] == "123,4"
    for start in (
        lambda x: x.search("eclipse", limit=1, since_id=typed, until_id=typed),
        lambda x: x.user(id=1).posts(limit=1, since_id=typed, until_id=typed),
    ):
        params = sent(X, start, "t").params
        assert str(params["since_id"]) == str(params["until_id"]) == "123"


@pytest.mark.parametrize(
    "typed",
    ["https://x.com/NASA", "https://x.com/NASA/status/", "https://example.com/NASA/status/1"],
)
def test_what_is_no_post_on_x_is_refused(typed):
    for start in (
        lambda x: x.post(typed),
        lambda x: x.posts([typed]),
        lambda x: x.search("eclipse", limit=1, since_id=typed),
    ):
        assert "is not the address of a post on X: give the post's id" in refused(X, start, "t")


# GitHub


def github(**options: Any) -> Callable[[Callable[[Any], Any]], Request]:
    return lambda start: sent(GitHub, start, **options)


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
        "https://github.com",
        "https://github.com/python/cpython",
        "https://github.com/settings",
        "https://github.com/Topics",
        "https://github.com/orgs",
        "https://gitlab.com/python",
        "https://docs.github.com/python",
    ],
)
def test_what_is_no_account_on_github_is_refused(typed):
    for start in (lambda g: g.user(typed), lambda g: g.org(typed)):
        said = refused(GitHub, start)
        assert said.startswith(f"{typed!r} is not the address of an account on github.com")
        assert said.endswith("give a login name, or an address like https://github.com/login")


@pytest.mark.parametrize(
    "typed",
    [
        "python/cpython",
        "/python/cpython/",
        "https://github.com/python/cpython",
        "https://github.com/python/cpython.git",
        "http://www.github.com/python/cpython/",
        "github.com/python/cpython?tab=readme-ov-file#readme",
        "https://github.com/python/cpython/issues",
    ],
)
def test_github_repositories(typed):
    assert sent(GitHub, lambda g: g.repo(typed)).url.endswith("/repos/python/cpython")
    # The edges use the name, without a lookup.
    forks = sent(GitHub, lambda g: g.repo(typed).forks())
    assert forks.url.endswith("/repos/python/cpython/forks")


@pytest.mark.parametrize(
    "typed",
    [
        "python",
        "a/b/c",
        "https://github.com/python",
        "https://github.com/python/cpython/issues/5",
        "https://github.com/python/cpython/tree/main",
        "https://github.com/orgs/python/repositories",
        "https://github.com/topics/python",
        "https://gitlab.com/python/cpython",
    ],
)
def test_what_is_no_repository_on_github_is_refused(typed):
    said = refused(GitHub, lambda g: g.repo(typed))
    assert said == (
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
    assert f"an address like https://{site}/owner/name" in said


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


def test_what_is_another_page_of_hackernews_is_refused():
    user, item = "https://news.ycombinator.com/user?id=pg", "https://news.ycombinator.com/item?id=1"
    for typed in (user, "https://news.ycombinator.com/item", "https://example.com/item?id=1"):
        said = refused(HackerNews, lambda hn, typed=typed: hn.items([typed]))
        assert said.startswith(f"{typed!r} is not the address of an item: give the item's id")
    for typed in (item, "https://news.ycombinator.com/user", "https://example.com/user?id=pg"):
        said = refused(HackerNews, lambda hn, typed=typed: hn.user(typed))
        assert said.startswith(f"{typed!r} is not the address of a user: give a username")


# Kick


@pytest.mark.parametrize(
    "typed",
    ["xqc", "@xqc", "https://kick.com/xqc", "https://www.kick.com/xqc/videos?sort=views"],
)
def test_kick_channels(typed):
    assert sent(Kick, lambda kick: kick.channel(typed), "i", "s").params["slug"] == "xqc"
    params = sent(Kick, lambda kick: kick.channels([typed, "@xqc", "ann"]), "i", "s").params
    assert params["slug"] == ["xqc", "ann"]


@pytest.mark.parametrize(
    "typed",
    [
        "https://kick.com",
        "https://kick.com/xqc/videos/01a0251f-ef48-702d-9289-d66922da0e84",
        "https://kick.com/xqc?clip=clip_01GYXVB5Y8",
        "https://kick.com/category/chess",
        "https://kick.com/browse",
        "https://twitch.tv/xqc",
    ],
)
def test_what_is_no_channel_on_kick_is_refused(typed):
    said = refused(Kick, lambda kick: kick.channel(typed), "i", "s")
    assert said.startswith(f"{typed!r} is not the address of a channel on Kick: give the channel's")


def test_kick_says_what_to_do_with_an_address_that_has_no_id():
    channel, category = "https://kick.com/xqc", "https://kick.com/category/chess"
    for start in (lambda kick: kick.user(channel), lambda kick: kick.users([channel])):
        assert "start from channel() and follow users()" in refused(Kick, start, "i", "s")
    said = refused(Kick, lambda kick: kick.category(category), "i", "s")
    assert "find the category by its name with categories()" in said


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
    request = sent(Pinterest, lambda pinterest: pinterest.pin(typed), "t")
    assert request.url.endswith("/pins/664281013778109217")


@pytest.mark.parametrize(
    "typed",
    [
        "https://www.pinterest.com/ann/recipes/",
        "https://www.pinterest.com/pin/",
        "https://pinterest.example.com/pin/1",
        "https://notpinterest.com/pin/1",
    ],
)
def test_what_is_no_pin_is_refused(typed):
    said = refused(Pinterest, lambda pinterest: pinterest.pin(typed), "t")
    assert said.startswith(f"{typed!r} is not the address of a pin: give the pin's id")


def test_pinterest_addresses_without_an_id_are_refused():
    said = refused(Pinterest, lambda pinterest: pinterest.pin("https://pin.it/4AbCdEf"), "t")
    assert "is a short link, which has no id in it: open it" in said
    typed = "https://www.pinterest.com/ann/recipes/"
    said = refused(Pinterest, lambda pinterest: pinterest.board(typed), "t")
    assert "give the board's id, which is in what boards() returns" in said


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
        "https://stackoverflow.com/questions/1/why-is#11227809",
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


@pytest.mark.parametrize(
    ("site", "host"),
    [
        ("superuser", "superuser.com"),
        ("superuser.com", "superuser.com"),
        ("math", "math.stackexchange.com"),
        ("math.stackexchange.com", "math.stackexchange.com"),
        ("math.meta", "math.meta.stackexchange.com"),
        ("meta", "meta.stackexchange.com"),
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
    said = f"{typed!r} is on {host}, and this asks stackoverflow: give site={host!r} too"
    assert refused(StackExchange, lambda se: se.question(typed)) == said
    assert refused(StackExchange, lambda se: se.questions([1, typed])) == said


@pytest.mark.parametrize(
    ("kind", "typed"),
    [
        ("question", "https://stackoverflow.com/a/1"),
        ("question", "https://stackoverflow.com/users/1"),
        ("question", "https://stackoverflow.com/questions/tagged/python"),
        ("question", "https://stackoverflow.com"),
        ("answer", "https://stackoverflow.com/questions/1/a-title"),
        ("answer", "https://stackoverflow.com/questions/1/2026"),
        ("answer", "https://stackoverflow.com/q/1"),
        ("user", "https://stackoverflow.com/users"),
        ("user", "https://stackoverflow.com/questions/1"),
    ],
)
def test_what_is_something_else_on_stackexchange_is_refused(kind, typed):
    said = refused(StackExchange, lambda se: getattr(se, kind)(typed))
    assert said.startswith(f"{typed!r} does not name one {kind}: give an id, or an address like")


# Threads


@pytest.mark.parametrize(
    "typed",
    [
        "natgeo",
        "@natgeo",
        "https://www.threads.com/@natgeo",
        "https://www.threads.net/@natgeo/replies?hl=en",
        "threads.com/@natgeo/",
    ],
)
def test_threads_profiles(typed):
    profile = sent(Threads, lambda threads: threads.profile(typed), "t")
    posts = sent(Threads, lambda threads: threads.profile(typed).posts(), "t")
    search = sent(Threads, lambda threads: threads.search("x", author=typed), "t")
    assert profile.params["username"] == posts.params["username"] == "natgeo"
    assert search.params["author_username"] == "natgeo"


@pytest.mark.parametrize(
    "typed",
    [
        "https://www.threads.com/@meta/post/DDzbnVKx57R",
        "https://www.threads.com/t/DDzbnVKx57R",
        "https://www.threads.com/search",
        "https://www.instagram.com/@natgeo",
    ],
)
def test_what_is_no_profile_on_threads_is_refused(typed):
    said = refused(Threads, lambda threads: threads.profile(typed), "t")
    assert said.startswith(f"{typed!r} is not the address of a profile on Threads: give a username")


# Twitch


@pytest.mark.parametrize(
    "typed",
    [
        "twitchdev",
        "@twitchdev",
        "https://www.twitch.tv/twitchdev",
        "https://m.twitch.tv/twitchdev/videos?filter=all",
        "twitch.tv/twitchdev/",
    ],
)
def test_twitch_channels(typed):
    assert sent(Twitch, lambda tw: tw.user(typed), "i", "s").params["login"] == "twitchdev"
    params = sent(Twitch, lambda tw: tw.users([typed, "@twitchdev"]), "i", "s").params
    assert params["login"] == ["twitchdev"]
    streams = sent(Twitch, lambda tw: tw.streams(user_login=[typed, "ann"]), "i", "s")
    assert streams.params["user_login"] == ["twitchdev", "ann"]


@pytest.mark.parametrize(
    "typed",
    [
        "https://www.twitch.tv",
        "https://www.twitch.tv/twitchdev/clip/FaintLightGullWholeWheat",
        "https://www.twitch.tv/directory/category/chess",
        "https://www.twitch.tv/videos/1536751224",
        "https://clips.twitch.tv/FaintLightGullWholeWheat",
        "https://kick.com/twitchdev",
    ],
)
def test_what_is_no_channel_on_twitch_is_refused(typed):
    for start in (lambda tw: tw.user(typed), lambda tw: tw.streams(user_login=typed)):
        said = refused(Twitch, start, "i", "s")
        assert said.startswith(f"{typed!r} is not the address of a channel on Twitch: give a login")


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
    assert sent(Twitch, lambda tw: tw.video(typed), "i", "s").params["id"] == "1536751224"
    assert sent(Twitch, lambda tw: tw.videos([typed]), "i", "s").params["id"] == ["1536751224"]


@pytest.mark.parametrize(
    "typed",
    [
        "Faint-Light_1",
        "https://clips.twitch.tv/Faint-Light_1",
        "https://clips.twitch.tv/ann/Faint-Light_1",
        "https://clips.twitch.tv/embed?clip=Faint-Light_1&parent=example.com",
        "https://www.twitch.tv/ann/clip/Faint-Light_1?filter=clips",
        "https://m.twitch.tv/clip/Faint-Light_1",
    ],
)
def test_twitch_clips(typed):
    assert sent(Twitch, lambda tw: tw.clip(typed), "i", "s").params["id"] == "Faint-Light_1"
    assert sent(Twitch, lambda tw: tw.clips([typed]), "i", "s").params["id"] == ["Faint-Light_1"]


def test_twitch_teams():
    for typed in ("livecoders", "https://www.twitch.tv/team/livecoders"):
        params = sent(Twitch, lambda tw, typed=typed: tw.team(typed), "i", "s").params
        assert params["name"] == "livecoders"


@pytest.mark.parametrize(
    ("kind", "typed"),
    [
        ("video", "https://www.twitch.tv/ann"),
        ("video", "https://www.twitch.tv/ann/videos"),
        ("video", "https://clips.twitch.tv/FaintLight"),
        ("clip", "https://www.twitch.tv/ann"),
        ("clip", "https://clips.twitch.tv/"),
        ("clip", "https://clips.twitch.tv/embed"),
        ("clip", "https://example.com/ann/clip/FaintLight"),
        ("team", "https://www.twitch.tv/livecoders"),
    ],
)
def test_what_is_something_else_on_twitch_is_refused(kind, typed):
    said = refused(Twitch, lambda tw: getattr(tw, kind)(typed), "i", "s")
    assert said.startswith(f"{typed!r} is not the address of a {kind} on Twitch: give the {kind}'s")


def test_a_category_on_twitch_is_found_by_its_exact_name():
    typed = "https://www.twitch.tv/directory/category/just-chatting"
    for start in (lambda tw: tw.game(typed), lambda tw: tw.games(["Chess", typed])):
        assert "does not have the exact name of the category" in refused(Twitch, start, "i", "s")
    # Names are free text, and some look a little like an address.
    assert sent(Twitch, lambda tw: tw.game("Vs.Mode/2"), "i", "s").params["name"] == "Vs.Mode/2"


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
        ("channel", "https://www.youtube.com/%40BBCNews", "forHandle", "@BBCNews"),
        ("channel", "youtube.com/user/bbcnews", "forUsername", "bbcnews"),
        ("channel", "/@BBCNews", "forHandle", "@BBCNews"),
        ("video", "https://www.youtube.com/watch?v=v-1&t=10s", "id", "v-1"),
        ("video", "HTTPS://YouTube.com/watch?app=desktop&v=v-1", "id", "v-1"),
        ("video", "youtube.com/watch?v=v-1", "id", "v-1"),
        ("video", "https://music.youtube.com/watch?v=v-1&list=PL1", "id", "v-1"),
        ("video", "https://www.youtubekids.com/watch?v=v-1", "id", "v-1"),
        ("video", "https://www.youtube-nocookie.com/embed/v-1?rel=0", "id", "v-1"),
        ("video", "https://www.youtubeeducation.com/embed/v-1", "id", "v-1"),
        ("video", "https://youtu.be/v-1?si=abc", "id", "v-1"),
        ("video", "youtu.be/v-1", "id", "v-1"),
        ("video", "/watch?v=v-1", "id", "v-1"),
        ("videos", "https://m.youtube.com/shorts/v-1", "id", "v-1"),
        ("playlist", "https://www.youtube.com/playlist?list=PL1", "id", "PL1"),
        ("playlist", "https://music.youtube.com/playlist?list=PL1", "id", "PL1"),
        ("playlist", "https://youtu.be/v-1?list=PL1", "id", "PL1"),
        ("comment thread", "Ugz_1", "id", "Ugz_1"),
        ("comment thread", "https://www.youtube.com/watch?v=v-1&lc=Ugz_1", "id", "Ugz_1"),
    ],
)
def test_youtube(kind, typed, name, value):
    assert sent(YouTube, lambda youtube: YOUTUBE[kind](youtube, typed), "k").params[name] == value


def test_a_comment_thread_on_youtube_known_by_its_address_is_not_looked_up():
    typed = "https://www.youtube.com/watch?v=v-1&lc=Ugz_1"
    request = sent(YouTube, lambda youtube: youtube.comment_thread(typed).replies(), "k")
    assert request.params["parentId"] == "Ugz_1"


@pytest.mark.parametrize(
    ("kind", "path", "example"),
    [
        ("channel", f"channel/{CHANNEL}", "https://www.youtube.com/@handle"),
        ("channel", "@BBCNews", "https://www.youtube.com/@handle"),
        ("channel", "user/bbcnews", "https://www.youtube.com/@handle"),
        ("video", "watch?v=v-1", "https://www.youtube.com/watch?v=id"),
        ("videos", "embed/v-1", "https://www.youtube.com/watch?v=id"),
        ("playlist", "playlist?list=PL1", "https://www.youtube.com/playlist?list=id"),
        ("comment thread", "watch?v=v-1&lc=Ugz_1", "https://www.youtube.com/watch?v=id&lc=id"),
    ],
)
@pytest.mark.parametrize(
    "site",
    [
        "https://evil.example/",
        "evil.example/",
        "//evil.example/",
        "https://notyoutube.com/",
        "https://youtube.com.evil.example/",
        "https://youtube.com@evil.example/",
        "https://evil.example/youtube.com/",
    ],
)
def test_an_address_on_another_site_is_refused_on_youtube(kind, path, example, site):
    said = refused(YouTube, lambda youtube: YOUTUBE[kind](youtube, site + path), "k")
    noun = kind.removesuffix("s")
    assert said.startswith(f"{site + path!r} is not the address of a {noun} on YouTube: give ")
    assert said.endswith(f"an address like {example}")


@pytest.mark.parametrize(
    ("kind", "typed"),
    [
        ("channel", "https://www.youtube.com/watch?v=v-1"),
        ("channel", "https://youtu.be/v-1"),
        ("channel", "BBC/News"),
        ("video", "https://www.youtube.com/@BBCNews"),
        ("video", "https://youtu.be"),
        ("video", "a/b"),
        ("playlist", "https://www.youtube.com/watch?v=v-1"),
        ("comment thread", "https://www.youtube.com/watch?v=v-1"),
        # A reply has the id of its thread in front of its own.
        ("comment thread", "https://www.youtube.com/watch?v=v-1&lc=Ugz_1.9a"),
    ],
)
def test_what_is_something_else_on_youtube_is_refused(kind, typed):
    said = refused(YouTube, lambda youtube: YOUTUBE[kind](youtube, typed), "k")
    assert said.startswith(f"{typed!r} is not the address of a {kind} on YouTube: give ")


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
        "https://bsky.app/profile/a.example/followers",
        "bsky.app/profile/a.example",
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


@pytest.mark.parametrize("argument", BLUESKY_ACCOUNTS)
@pytest.mark.parametrize("kind", BLUESKY_RECORDS)
def test_what_an_account_made_is_no_account_on_bluesky(argument, kind):
    start, _ = BLUESKY_ACCOUNTS[argument]
    path, collection, _ = BLUESKY_RECORDS[kind]
    for typed, form in (
        (f"https://bsky.app/profile/a.example/{path}", "address"),
        (f"https://deer.social/profile/a.example/{path}/liked-by", "address"),
        (f"at://did:plc:a/{collection}/3k", "URI"),
    ):
        said = refused(Bluesky, lambda bluesky, typed=typed: start(bluesky, typed))
        assert said == (
            f"{typed!r} is the {form} of a {kind}, which {kind}() takes: for an account, give its "
            "handle or its DID, or an address like https://bsky.app/profile/bsky.app"
        )


@pytest.mark.parametrize(
    "typed",
    [
        "https://bsky.app",
        "https://bsky.app/search?q=a",
        "https://bsky.app/profile",
        "https://bsky.app/profile/a.example/labeler/liked-by",
        "https://x.com/NASA",
        "at://did:plc:a/app.bsky.feed.like/3k",
    ],
)
def test_what_is_no_account_on_bluesky_is_refused(typed):
    for start, _ in BLUESKY_ACCOUNTS.values():
        said = refused(Bluesky, lambda bluesky, start=start: start(bluesky, typed))
        assert said == (
            f"{typed!r} is not the address of an account on Bluesky: give its handle or its DID, "
            "or an address like https://bsky.app/profile/bsky.app"
        )
