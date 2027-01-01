"""Bluesky.

The first half replays recordings of the real API (``pytest --record -k bluesky``
makes them again, and logs in once to do it). Everyone other than @bsky.app
and @atproto.com who likes, reposts, replies, follows or turns up in a search
or a feed is replaced with a stand-in by ``ANONYMISE`` before a recording is
saved, and so is what they wrote. The second half uses hand-written responses
for sessions and for errors that cannot be recorded on demand.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    Query,
    QuotaExceededError,
    RateLimitError,
    Request,
    Retry,
    ServerError,
)
from socialreaper.platforms.bluesky import Bluesky, Feeds, Lists, Posts, Profiles
from socialreaper.testing import (
    REDACTED,
    MockTransport,
    RecordingTransport,
    instant,
    json_response,
)

from .anonymiser import Anonymiser, Rule

BSKY = "did:plc:z72i7hdynmk6r22z27h6tvur"
ATPROTO = "did:plc:ewvi7nxzyoun6zhxrhs64oiz"
POST_URL = "https://bsky.app/profile/atproto.com/post/3n3uoteu65s2m"
POST = f"at://{ATPROTO}/app.bsky.feed.post/3n3uoteu65s2m"
FEED_URL = "https://bsky.app/profile/bsky.app/feed/whats-hot"
FEED = f"at://{BSKY}/app.bsky.feed.generator/whats-hot"
LIST = f"at://{BSKY}/app.bsky.graph.list/3lvpca43j5z26"

PUBLIC = "https://public.api.bsky.app/xrpc/"
SEARCH = "https://api.bsky.app/xrpc/"
SERVICE = "https://bsky.social/xrpc/"

CREDENTIALS = {"identifier": "test.example", "app_password": "test-app-password"}


def _stranger_ref(item) -> bool:
    """A reference to someone else's record, such as the post a reply answers.

    The DID in its URI cannot be swapped on its own, so the URI is emptied.
    """
    if set(item) - {"$type"} != {"cid", "uri"} or not isinstance(item["uri"], str):
        return False
    return item["uri"].removeprefix("at://").split("/")[0] not in (BSKY, ATPROTO)


ANONYMISE = Anonymiser(
    # A profile, or the session of the account in .env.
    Rule(
        lambda item: "did" in item and "handle" in item,
        ids=["did"],
        handles=["handle"],
        names=["displayName"],
        text=["description"],
        urls=["avatar", "banner"],
        clear=["status", "pinnedPost", "website", "email", "didDoc"],
    ),
    # A post, or a post quoted inside another.
    Rule(
        lambda item: "uri" in item and "author" in item and ("record" in item or "value" in item),
        owner="author",
        ids=["cid"],
        text=["record.text", "value.text"],
        clear=["record.facets", "value.facets", "record.embed", "value.embed", "embed", "embeds"],
    ),
    # A feed generator or a list.
    Rule(
        lambda item: "uri" in item and "creator" in item,
        owner="creator",
        ids=["cid"],
        names=["displayName", "name"],
        text=["description"],
        urls=["avatar"],
        clear=["descriptionFacets"],
    ),
    # Someone named in a post that is kept.
    Rule(lambda item: item.get("$type") == "app.bsky.richtext.facet#mention", ids=["did"]),
    Rule(_stranger_ref, clear=["uri"]),
    # Who may reply to a post, and the replies its author hid.
    Rule(lambda item: item.get("$type") == "app.bsky.feed.threadgate", clear=["hiddenReplies"]),
    # A status on a profile that is kept, such as a link to someone's livestream.
    Rule(lambda item: "isActive" in item and "record" in item, clear=["embed", "record.embed"]),
    keep=[BSKY, ATPROTO],
)


@pytest.fixture
def bluesky(make_client) -> Bluesky:
    return make_client(Bluesky, anonymise=ANONYMISE, **CREDENTIALS)


@pytest.fixture
def paged(make_client) -> Bluesky:
    """A client that asks for two items a page, so that short recordings span pages."""
    return make_client(Bluesky, fixed={"page_size": 2}, anonymise=ANONYMISE, **CREDENTIALS)


def recorded(client: Bluesky) -> list[dict]:
    """The requests in the cassette behind a client. Empty under ``--live``, which has none."""
    cassette = getattr(client._transport, "cassette", None)
    return [i["request"] for i in cassette.interactions] if cassette else []


def hide_account(client: Bluesky) -> None:
    """While recording, take what identifies the account in ``.env`` out of the cassette.

    The scrubber only knows the credentials. A session response also holds the
    account's DID, email address and DID document, and whatever is read through a
    session has ``viewer`` fields that say how the account relates to what it shows.
    """
    transport = client._transport
    if not isinstance(transport, RecordingTransport):
        return
    interactions = transport.cassette.interactions
    dids = {
        i["response"]["json"]["did"]
        for i in interactions
        if i["request"]["url"].endswith("createSession") and "did" in i["response"].get("json", {})
    }

    def clean(value: Any, name: str = "") -> Any:
        if name in ("email", "didDoc"):
            return REDACTED
        if isinstance(value, dict):
            return {k: clean(v, k) for k, v in value.items() if k != "viewer"}
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str):
            for did in dids:
                value = value.replace(did, "did:plc:REDACTED")
        return value

    for interaction in interactions:
        interaction["request"] = clean(interaction["request"])
        interaction["response"] = clean(interaction["response"])


def test_profile(bluesky, first):
    profile = first(bluesky.profile("bsky.app"))
    assert profile["did"] == BSKY
    assert profile["handle"] == "bsky.app"
    assert {"displayName", "description", "followersCount", "followsCount", "postsCount"} <= (
        profile.keys()
    )
    assert bluesky.session is None


def test_profiles(bluesky, collect):
    profiles = collect(
        bluesky.profiles(["@bsky.app", ATPROTO, "socialreaper-no-such-account.bsky.social"])
    )
    assert sorted(profile["handle"] for profile in profiles) == ["atproto.com", "bsky.app"]


def test_missing_items(bluesky, first):
    with pytest.raises(NotFoundError, match="not found"):
        first(bluesky.profile("socialreaper-no-such-account.bsky.social"))
    with pytest.raises(NotFoundError, match="no such post"):
        first(bluesky.post(f"at://{BSKY}/app.bsky.feed.post/3aaaaaaaaaa2a"))
    # A handle that leads nowhere fails before the post is asked for.
    with pytest.raises(NotFoundError):
        first(
            bluesky.post(
                "https://bsky.app/profile/socialreaper-no-such-account.bsky.social/post/3aaaaaaaaaa2a"
            ).likes()
        )


def test_profile_posts_follow_pages(paged, collect):
    items = collect(paged.profile("atproto.com").posts(limit=3, exclude="replies"))
    assert len(items) == 3
    assert len({item["post"]["uri"] for item in items}) == 3
    post = items[0]["post"]
    assert {"uri", "cid", "author", "record", "likeCount", "repostCount", "replyCount"} <= (
        post.keys()
    )
    assert post["record"]["$type"] == "app.bsky.feed.post"
    assert all("reply" not in item for item in items)
    if requests := recorded(paged):
        # No profile lookup first, and the second page continues from the first's cursor.
        assert [r["url"] for r in requests] == [PUBLIC + "app.bsky.feed.getAuthorFeed"] * 2
        assert "cursor" not in requests[0]["params"]
        assert requests[1]["params"]["cursor"]


def test_followers_and_follows(bluesky, collect):
    follows = collect(bluesky.profile("bsky.app").following(limit=3))
    assert len(follows) == 3
    assert all({"did", "handle"} <= profile.keys() for profile in follows)
    followers = collect(bluesky.profile(ATPROTO).followers(limit=2))
    assert len(followers) == 2
    assert all(profile["did"].startswith("did:") for profile in followers)


def test_post_and_its_edges(bluesky, collect, first):
    post = first(bluesky.post(POST_URL))
    assert post["uri"] == POST
    assert post["author"]["handle"] == "atproto.com"
    assert {"record", "likeCount", "repostCount", "replyCount", "quoteCount"} <= post.keys()

    likes = collect(bluesky.post(POST_URL).likes(limit=2))
    assert len(likes) == 2
    assert all({"actor", "createdAt", "indexedAt"} <= like.keys() for like in likes)
    reposts = collect(bluesky.post(POST_URL).reposts(limit=2))
    assert len(reposts) == 2
    assert all("handle" in profile for profile in reposts)
    quotes = collect(bluesky.post(POST_URL).quotes(limit=2))
    assert 0 < len(quotes) <= 2
    assert all(quote["record"]["$type"] == "app.bsky.feed.post" for quote in quotes)
    if urls := [r["url"] for r in recorded(bluesky)]:
        # The handle in the URL was looked up once for all four.
        assert urls.count(PUBLIC + "com.atproto.identity.resolveHandle") == 1
        assert urls.count(PUBLIC + "app.bsky.feed.getPosts") == 1


def test_replies_and_thread(bluesky, collect, first):
    replies = collect(bluesky.post(POST).replies(limit=3))
    assert len(replies) == 3
    for reply in replies:
        assert reply["$type"] == "app.bsky.feed.defs#threadViewPost"
        assert reply["post"]["record"]["reply"]["parent"]["uri"] == POST

    thread = first(bluesky.post(POST).thread(depth=1, parent_height=0))
    assert thread["post"]["uri"] == POST
    assert len(thread["replies"]) >= 3
    assert "parent" not in thread


def test_search(bluesky, collect):
    posts = collect(bluesky.search("atproto", author="atproto.com", since="2026-01-01", limit=2))
    assert len(posts) == 2
    assert all(post["author"]["did"] == ATPROTO for post in posts)
    assert all(post["record"]["createdAt"] >= "2026-01-01" for post in posts)
    if requests := recorded(bluesky):
        (request,) = requests
        assert request["url"] == SEARCH + "app.bsky.feed.searchPosts"
        assert request["params"]["since"] == "2026-01-01T00:00:00Z"
    assert bluesky.session is None


def test_search_users(bluesky, collect):
    profiles = collect(bluesky.search_profiles("bluesky", limit=3))
    assert len(profiles) == 3
    assert "bsky.app" in [profile["handle"] for profile in profiles]


def test_profile_posts_chain_to_likes(bluesky, collect):
    likes = collect(
        bluesky.profile("atproto.com")
        .posts(limit=2, exclude="replies")
        .likes(limit=2)
        .with_parent("post")
    )
    assert len(likes) == 4
    assert len({like["post"] for like in likes}) == 2
    assert all(like["post"].startswith("at://did:") for like in likes)
    assert all(like["actor"]["did"].startswith("did:") for like in likes)


def test_lists(bluesky, collect, first):
    lists = collect(bluesky.profile("bsky.app").lists())
    assert LIST in [found["uri"] for found in lists]
    found = first(bluesky.list(LIST))
    assert found["uri"] == LIST
    assert {"name", "purpose", "creator"} <= found.keys()
    members = collect(bluesky.list(LIST).members(limit=3))
    assert len(members) == 3
    assert all(member["subject"]["did"].startswith("did:") for member in members)
    items = collect(bluesky.list(LIST).posts(limit=2))
    assert len(items) == 2
    assert all("uri" in item["post"] for item in items)


def test_feeds(bluesky, collect, first):
    feed = first(bluesky.feed(FEED_URL))
    assert feed["view"]["uri"] == FEED
    assert {"isOnline", "isValid"} <= feed.keys()
    items = collect(bluesky.feed(FEED_URL).posts(limit=2))
    assert len(items) == 2
    assert all(item["post"]["uri"].startswith("at://did:") for item in items)
    feeds = collect(bluesky.profile("bsky.app").feeds(limit=2))
    assert len(feeds) == 2
    assert all(found["creator"]["did"] == BSKY for found in feeds)


def test_generic_calls(bluesky, fetch, collect):
    body = fetch(bluesky, "app.bsky.actor.getProfile", params={"actor": "atproto.com"})
    assert body["did"] == ATPROTO
    follows = collect(
        bluesky.paginate("app.bsky.graph.getFollows", params={"actor": BSKY, "limit": 2}, limit=3)
    )
    assert len(follows) == 3
    assert len({profile["did"] for profile in follows}) == 3


def test_resume_part_way_through(paged):
    query = paged.profile(BSKY).following(limit=3)
    everything = [profile["did"] for profile in query]
    iterator = iter(query)
    taken = [next(iterator)["did"] for _ in range(2)]
    rest = [profile["did"] for profile in query.resume(iterator.checkpoint)]
    assert taken + rest == everything
    assert len(everything) == 3


def test_search_carries_on_with_a_session(paged, collect):
    try:
        posts = collect(paged.search("atproto", author="atproto.com", limit=3))
    finally:
        hide_account(paged)
    assert len(posts) == 3
    assert len({post["uri"] for post in posts}) == 3
    assert paged.session is not None
    if requests := recorded(paged):
        # Bluesky gave the first page away, refused the second, and answered
        # it once the client had logged in.
        assert [r["url"] for r in requests] == [
            SEARCH + "app.bsky.feed.searchPosts",
            SEARCH + "app.bsky.feed.searchPosts",
            SERVICE + "com.atproto.server.createSession",
            SERVICE + "app.bsky.feed.searchPosts",
        ]
        assert requests[1]["params"] == requests[3]["params"]
        assert requests[2]["json"] == {"identifier": REDACTED, "password": REDACTED}


def test_timeline_and_own_likes(bluesky, collect, request):
    if request.config.getoption("--record") or request.config.getoption("--live"):
        pytest.skip("would record the home feed and the likes of the account in .env")
    items = collect(bluesky.timeline(limit=2))
    assert len(items) == 2
    assert all("uri" in item["post"] for item in items)
    liked = collect(bluesky.profile(CREDENTIALS["identifier"]).likes(limit=2))
    assert len(liked) == 1
    assert bluesky.session is not None


# -- hand-written responses ----------------------------------------------------


def session(number: int = 1) -> Any:
    return json_response(
        {
            "accessJwt": f"access-{number}",
            "refreshJwt": f"refresh-{number}",
            "did": "did:plc:me",
            "handle": "me.example",
            "active": True,
        }
    )


PROFILE = {
    "did": "did:plc:a",
    "handle": "a.example",
    "displayName": "A",
    "labels": [{"src": "did:plc:a", "val": "!no-unauthenticated"}],
    "followersCount": 1,
    "postsCount": 2,
}
EXPIRED = json_response({"error": "ExpiredToken", "message": "Token has expired"}, 400)
DAY = "2026-12-28T00:00:00"
FEED_PAGE = json_response({"feed": [{"post": {"uri": "at://did:plc:a/app.bsky.feed.post/1"}}]})


def offline(*responses, **options) -> tuple[Bluesky, MockTransport]:
    transport = MockTransport(list(responses))
    client = Bluesky(transport=transport, **options)
    instant(client)
    return client, transport


def signed_in(*responses, **options) -> tuple[Bluesky, MockTransport]:
    return offline(*responses, identifier="me.example", app_password="the-app-password", **options)


def test_public_data_is_read_without_logging_in():
    client, transport = signed_in(json_response({"did": "did:plc:a", "handle": "a.example"}))
    assert client.profile("@a.example").collect() == [{"did": "did:plc:a", "handle": "a.example"}]
    (request,) = transport.requests
    assert request.url == PUBLIC + "app.bsky.actor.getProfile"
    assert request.params == {"actor": "a.example"}
    assert "Authorization" not in request.headers
    assert client.session is None


def test_the_timeline_logs_in_first():
    client, transport = offline(
        session(), FEED_PAGE, identifier="@me.example", app_password="the-app-password"
    )
    assert len(client.timeline(limit=5).collect()) == 1
    login, timeline = transport.requests
    assert login.method == "POST"
    assert login.url == SERVICE + "com.atproto.server.createSession"
    assert login.json == {"identifier": "me.example", "password": "the-app-password"}
    assert timeline.url == SERVICE + "app.bsky.feed.getTimeline"
    assert timeline.params == {"limit": "5"}
    assert timeline.headers["Authorization"] == "Bearer access-1"
    assert client.session == {
        "accessJwt": "access-1",
        "refreshJwt": "refresh-1",
        "did": "did:plc:me",
        "handle": "me.example",
    }


def test_the_login_loses_the_whitespace_around_it():
    client, transport = offline(
        session(), FEED_PAGE, identifier=" me.example\n", app_password="the-app-password\n"
    )
    client.timeline(limit=5).collect()
    assert transport.requests[0].json == {
        "identifier": "me.example",
        "password": "the-app-password",
    }


@pytest.mark.parametrize("service", ["https://pds.example/", "HTTPS://pds.example"])
def test_an_account_on_its_own_server_logs_in_there(service):
    client, transport = signed_in(session(), FEED_PAGE, service=service)
    client.profile("me.example").likes().collect()
    assert [request.url for request in transport.requests] == [
        "https://pds.example/xrpc/com.atproto.server.createSession",
        "https://pds.example/xrpc/app.bsky.feed.getActorLikes",
    ]
    assert transport.requests[1].params == {"actor": "me.example", "limit": "100"}


def test_the_page_size_follows_the_client():
    answers = [json_response({"actors": []}) for _ in range(4)]
    client, transport = offline(*answers, page_size=30)
    client.search_profiles("cats").collect()
    client.search_profiles("cats", limit=5).collect()
    client.page_size = None
    client.search_profiles("cats").collect()
    client.search_profiles("cats", limit=500).collect()
    sizes = [request.params["limit"] for request in transport.requests]
    assert sizes == ["30", "5", "100", "100"]


def test_credentials_come_as_a_pair_and_some_calls_need_them():
    with pytest.raises(ConfigurationError, match="together"):
        Bluesky("me.example")
    with pytest.raises(ConfigurationError, match="together"):
        Bluesky(app_password="the-app-password")
    with pytest.raises(ConfigurationError, match="timeline needs"):
        Bluesky().timeline()
    with pytest.raises(ConfigurationError, match="reading your own account's likes needs"):
        Bluesky().profile("me.example").likes()


def test_an_expired_token_is_renewed_with_the_refresh_token():
    client, transport = signed_in(session(1), EXPIRED, session(2), FEED_PAGE)
    assert len(client.timeline().collect()) == 1
    assert [request.url.rsplit(".", 1)[-1] for request in transport.requests] == [
        "createSession",
        "getTimeline",
        "refreshSession",
        "getTimeline",
    ]
    renewal = transport.requests[2]
    assert renewal.method == "POST"
    assert renewal.headers["Authorization"] == "Bearer refresh-1"
    assert renewal.json is None
    assert transport.requests[3].headers["Authorization"] == "Bearer access-2"
    assert client.session["refreshJwt"] == "refresh-2"


def test_an_earlier_session_is_used_instead_of_logging_in():
    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0", "did": "did:plc:me"}
    for given in (earlier, json.dumps(earlier)):
        client, transport = signed_in(FEED_PAGE, session=given)
        client.timeline().collect()
        (request,) = transport.requests
        assert request.headers["Authorization"] == "Bearer access-0"

    # Once its access token has run out, it is renewed, still without the password.
    client, transport = offline(EXPIRED, session(1), FEED_PAGE, session=earlier)
    client.timeline().collect()
    assert [request.url.rsplit(".", 1)[-1] for request in transport.requests] == [
        "getTimeline",
        "refreshSession",
        "getTimeline",
    ]
    assert transport.requests[1].headers["Authorization"] == "Bearer refresh-0"


def test_a_session_can_come_from_the_environment():
    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0", "did": "did:plc:me"}
    transport = MockTransport([FEED_PAGE])
    environ = {"SOCIALREAPER_BLUESKY_SESSION": json.dumps(earlier)}
    client = Bluesky.from_env(environ=environ, transport=transport)
    client.timeline().collect()
    (request,) = transport.requests
    assert request.headers["Authorization"] == "Bearer access-0"


def test_a_refresh_token_that_is_turned_down_means_logging_in_again():
    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0"}
    client, transport = signed_in(EXPIRED, EXPIRED, session(1), FEED_PAGE, session=earlier)
    assert len(client.timeline().collect()) == 1
    assert [request.url.rsplit(".", 1)[-1] for request in transport.requests] == [
        "getTimeline",
        "refreshSession",
        "createSession",
        "getTimeline",
    ]

    # With no password to fall back on, that is the end.
    client, transport = offline(EXPIRED, EXPIRED, session=earlier)
    with pytest.raises(AuthenticationError, match="no app_password"):
        client.timeline().collect()
    assert len(transport.requests) == 2


def test_replaced_tokens_are_still_secrets():
    client, _ = signed_in(session(1), EXPIRED, session(2), FEED_PAGE)
    client.timeline().collect()
    assert set(client._session.secrets()) == {
        "the-app-password",
        "access-1",
        "refresh-1",
        "access-2",
        "refresh-2",
    }

    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0"}
    client, _ = signed_in(EXPIRED, EXPIRED, session(1), FEED_PAGE, session=earlier)
    client.timeline().collect()
    assert {"access-0", "refresh-0"} <= set(client._session.secrets())


def test_a_session_that_is_not_a_json_object_is_a_configuration_error():
    for wrong in ("not json", "[]", "{}", '{"did": "did:plc:me"}', ["access-0"]):
        with pytest.raises(ConfigurationError, match="session must be"):
            Bluesky(session=wrong)


REFUSED = json_response(text="", status=403)


def sent(transport: MockTransport) -> list[tuple[str, str | None]]:
    """The host, method and token of each request."""
    return [
        (request.url.replace("/xrpc/", " "), request.headers.get("Authorization"))
        for request in transport.requests
    ]


def test_a_saved_session_that_has_run_out_is_renewed_when_a_method_moves_to_it(collect):
    page = json_response({"posts": [{"uri": "at://a/x/1"}], "cursor": "abc"})
    last = json_response({"posts": [{"uri": "at://a/x/2"}]})
    public, service = "https://api.bsky.app", "https://bsky.social"
    search, server = "app.bsky.feed.searchPosts", "com.atproto.server"
    moved = [
        (f"{public} {search}", None),
        (f"{public} {search}", None),
        (f"{service} {search}", "Bearer access-0"),
    ]

    # The request that is moved is refused twice: for having no session, and
    # then for its token.
    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0", "did": "did:plc:me"}
    client, transport = signed_in(page, REFUSED, EXPIRED, session(1), last, session=earlier)
    assert len(collect(client.search("cats"))) == 2
    assert sent(transport) == [
        *moved,
        (f"{service} {server}.refreshSession", "Bearer refresh-0"),
        (f"{service} {search}", "Bearer access-1"),
    ]

    # With a password and no refresh token, a login replaces it.
    client, transport = signed_in(
        page, REFUSED, EXPIRED, session(1), last, session={"accessJwt": "access-0"}
    )
    assert len(collect(client.search("cats"))) == 2
    assert sent(transport) == [
        *moved,
        (f"{service} {server}.createSession", None),
        (f"{service} {search}", "Bearer access-1"),
    ]

    # Each happens once. A new token that is turned down as well ends the query.
    client, transport = signed_in(page, REFUSED, EXPIRED, session(1), EXPIRED, session=earlier)
    with pytest.raises(AuthenticationError, match="Token has expired"):
        collect(client.search("cats"))
    assert len(transport.requests) == 5

    # A token that still works is not renewed.
    for given in (earlier, {"accessJwt": "access-0"}):
        client, transport = offline(page, REFUSED, last, session=given)
        assert len(collect(client.search("cats"))) == 2
        assert sent(transport) == moved


def test_a_method_that_moves_to_a_session_in_use_leaves_its_token_alone(collect):
    client, transport = signed_in(session(1), FEED_PAGE, REFUSED, json_response({"posts": []}))
    collect(client.timeline())
    assert collect(client.search("cats")) == []
    assert sent(transport)[2:] == [
        ("https://api.bsky.app app.bsky.feed.searchPosts", None),
        ("https://bsky.social app.bsky.feed.searchPosts", "Bearer access-1"),
    ]


def test_concurrent_queries_renew_an_expired_token():
    class Slow(MockTransport):
        """Answers the session's host more slowly than the public one."""

        async def asend(self, request: Request) -> Any:
            await asyncio.sleep(0.02 if request.url.startswith(SERVICE) else 0.005)
            return self._answer(request)

    def answer(request: Request) -> Any:
        if request.url.endswith("refreshSession"):
            return session(1)
        if not request.url.startswith(SERVICE):
            return FEED_PAGE
        if request.headers.get("Authorization") != "Bearer access-1":
            return EXPIRED
        return FEED_PAGE

    transport = Slow(answer)
    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0", "did": "did:plc:me"}
    client = Bluesky(session=earlier, transport=transport)
    instant(client)

    async def together() -> list[list[Any]]:
        return await asyncio.gather(
            client.timeline().acollect(), client.profile("b.example").posts().acollect()
        )

    timeline, posts = asyncio.run(together())
    assert len(timeline) == len(posts) == 1
    sent = [
        (request.url.rsplit(".", 1)[-1], request.headers.get("Authorization"))
        for request in transport.requests
    ]
    assert ("getAuthorFeed", None) in sent
    assert [request for request in sent if request[0] != "getAuthorFeed"] == [
        ("getTimeline", "Bearer access-0"),
        ("refreshSession", "Bearer refresh-0"),
        ("getTimeline", "Bearer access-1"),
    ]


def test_a_late_refusal_of_a_token_leaves_the_one_that_replaced_it_alone():
    class Slow(MockTransport):
        """Refuses the old token for the likes late, once the timeline has renewed it."""

        async def asend(self, request: Request) -> Any:
            answer = self._answer(request)
            late = request.url.endswith("getActorLikes") and answer.status == 400
            await asyncio.sleep(0.05 if late else 0.005)
            return answer

    def answer(request: Request) -> Any:
        if request.url.endswith("refreshSession"):
            return session(1)
        fresh = request.headers.get("Authorization") == "Bearer access-1"
        return FEED_PAGE if fresh else EXPIRED

    transport = Slow(answer)
    earlier = {"accessJwt": "access-0", "refreshJwt": "refresh-0"}
    client = Bluesky(session=earlier, transport=transport)
    instant(client)

    async def together() -> list[list[Any]]:
        return await asyncio.gather(
            client.timeline().acollect(), client.profile("me.example").likes().acollect()
        )

    assert [len(found) for found in asyncio.run(together())] == [1, 1]
    assert [(url.rsplit(".", 1)[-1], token) for url, token in sent(transport)] == [
        ("getTimeline", "Bearer access-0"),
        ("getActorLikes", "Bearer access-0"),
        ("refreshSession", "Bearer refresh-0"),
        ("getTimeline", "Bearer access-1"),
        ("getActorLikes", "Bearer access-1"),
    ]


@pytest.mark.parametrize(
    ("credentials", "start", "searches"),
    [
        ({"identifier": "me.example", "app_password": "the-app-password"}, "createSession", 3),
        # The first search to move finds out that the saved token has run out.
        ({"session": {"accessJwt": "access-0", "refreshJwt": "refresh-0"}}, "refreshSession", 4),
    ],
)
def test_concurrent_searches_all_carry_on_through_the_session(credentials, start, searches):
    class Slow(MockTransport):
        """Refuses the second pages of two searches late, once the first search has a session."""

        async def asend(self, request: Request) -> Any:
            late = request.params.get("cursor") and request.params.get("q") != "cats"
            await asyncio.sleep(0.05 if late and request.url.startswith(SEARCH) else 0.01)
            return self._answer(request)

    def answer(request: Request) -> Any:
        if request.url.endswith(("createSession", "refreshSession")):
            return session(1)
        cursor = request.params.get("cursor")
        if request.url.startswith(SEARCH) and cursor:
            return json_response(text="", status=403)
        if (
            request.url.startswith(SERVICE)
            and request.headers.get("Authorization") != "Bearer access-1"
        ):
            return EXPIRED
        query = request.params["q"]
        if cursor:
            return json_response({"posts": [{"uri": f"at://a/{query}/2"}]})
        return json_response({"posts": [{"uri": f"at://a/{query}/1"}], "cursor": "abc"})

    transport = Slow(answer)
    client = Bluesky(**credentials, transport=transport)
    instant(client)
    queries = ("cats", "dogs", "birds")

    async def together() -> list[list[Any]]:
        return await asyncio.gather(*(client.search(query).acollect() for query in queries))

    found = asyncio.run(together())
    assert [[post["uri"] for post in posts] for posts in found] == [
        [f"at://a/{query}/1", f"at://a/{query}/2"] for query in queries
    ]
    sent = [request.url.removeprefix(SERVICE) for request in transport.requests]
    assert sent.count(f"com.atproto.server.{start}") == 1
    assert sent.count("app.bsky.feed.searchPosts") == searches
    assert len(sent) == 7 + searches


def test_a_wrong_password_is_an_authentication_error():
    client, transport = signed_in(
        json_response(
            {"error": "AuthenticationRequired", "message": "Invalid identifier or password"}, 401
        )
    )
    with pytest.raises(AuthenticationError, match="Invalid identifier or password") as caught:
        client.timeline().collect()
    assert caught.value.code == "AuthenticationRequired"
    assert "the-app-password" not in str(caught.value)
    assert caught.value.request.json is None
    assert len(transport.requests) == 1


def test_the_daily_login_allowance_is_a_quota():
    client, transport = signed_in()
    transport._queue.append(
        json_response(
            {"error": "RateLimitExceeded", "message": "Rate Limit Exceeded"},
            429,
            {
                "ratelimit-limit": "10",
                "ratelimit-policy": "10;w=86400",
                "ratelimit-remaining": "0",
                "ratelimit-reset": str(client._time() + 7200),
            },
        )
    )
    with pytest.raises(QuotaExceededError, match="ten logins a day") as caught:
        client.timeline().collect()
    assert caught.value.retry_after == 7200
    assert len(transport.requests) == 1
    # Nothing waited, and what needs no session still works.
    assert client._sleep.__self__.sleeps == []
    transport._queue.append(json_response({"did": "did:plc:a"}))
    assert client.profile("a.example").collect() == [{"did": "did:plc:a"}]


def test_a_failing_login_service_is_tried_again():
    down = json_response(text="<html>502 Bad Gateway</html>", status=502)
    client, transport = signed_in(down, session(), FEED_PAGE)
    assert len(client.timeline().collect()) == 1
    assert len(transport.requests) == 3
    assert client._sleep.__self__.sleeps == [1.0]

    client, transport = signed_in(down, down, retry=Retry(attempts=1))
    with pytest.raises(NetworkError, match="HTTP 502"):
        client.timeline().collect()


def test_search_logs_in_when_bluesky_stops_giving_pages():
    def page(*uris: str, cursor: str | None = None) -> Any:
        body: dict[str, Any] = {"posts": [{"uri": uri} for uri in uris], "hitsTotal": 3}
        if cursor:
            body["cursor"] = cursor
        return json_response(body)

    client, transport = signed_in(
        page("at://a/x/1", "at://a/x/2", cursor="abc"),
        json_response(text="", status=403),
        session(),
        page("at://a/x/3"),
        page("at://a/x/4"),
        page_size=2,
    )
    found = client.search("cats", sort="top", tag=["a", "b"], until="2026-12-01").collect()
    assert [post["uri"] for post in found] == ["at://a/x/1", "at://a/x/2", "at://a/x/3"]
    first, refused, login, retried = transport.requests
    assert first.url == refused.url == SEARCH + "app.bsky.feed.searchPosts"
    assert first.params == {
        "limit": "2",
        "q": "cats",
        "sort": "top",
        "until": "2026-12-01T00:00:00Z",
        "tag": ["a", "b"],
    }
    assert "Authorization" not in refused.headers
    assert login.url == SERVICE + "com.atproto.server.createSession"
    assert retried.url == SERVICE + "app.bsky.feed.searchPosts"
    assert retried.params == refused.params == {**first.params, "cursor": "abc"}
    assert retried.headers["Authorization"] == "Bearer access-1"

    # From then on searches go through the session from their first page.
    client.search("dogs").collect()
    assert transport.requests[4].url == SERVICE + "app.bsky.feed.searchPosts"
    assert len(transport.requests) == 5


def test_the_language_of_a_search_is_called_lang_by_the_api():
    client, transport = offline(*[json_response({"posts": []}) for _ in range(2)])
    client.search("cats", language="en").collect()
    client.search("cats", params={"lang": "en"}).collect()
    assert [request.params["lang"] for request in transport.requests] == ["en", "en"]
    assert all("language" not in request.params for request in transport.requests)


def test_search_without_credentials_ends_after_the_first_page():
    client, transport = offline(
        json_response({"posts": [{"uri": "at://a/x/1"}], "cursor": "abc"}),
        json_response(
            {"error": "Forbidden", "message": "Request forbidden by administrative rules."}, 403
        ),
    )
    iterator = iter(client.search("cats"))
    assert next(iterator) == {"uri": "at://a/x/1"}
    with pytest.raises(AuthenticationError, match="pass identifier and app_password") as caught:
        next(iterator)
    assert caught.value.status == 403
    assert caught.value.checkpoint == iterator.checkpoint
    assert len(transport.requests) == 2


def test_a_method_that_wants_a_session_is_learnt():
    missing = json_response({"error": "AuthMissing", "message": "Authentication Required"}, 401)
    notifications = json_response({"notifications": [{"uri": "at://a/x/1"}]})
    client, transport = signed_in(missing, session(), notifications, notifications)
    method = "app.bsky.notification.listNotifications"
    assert client.fetch(method) == {"notifications": [{"uri": "at://a/x/1"}]}
    assert client.paginate(method).collect() == [{"uri": "at://a/x/1"}]
    assert [request.url for request in transport.requests] == [
        PUBLIC + method,
        SERVICE + "com.atproto.server.createSession",
        SERVICE + method,
        SERVICE + method,
    ]

    client, transport = offline(missing)
    with pytest.raises(AuthenticationError, match="listNotifications needs credentials"):
        client.fetch(method)


def test_a_refusal_from_a_public_host_leaves_the_session_alone():
    missing = json_response({"error": "AuthMissing", "message": "Authentication Required"}, 401)
    client, transport = signed_in(session(), FEED_PAGE, missing, FEED_PAGE)
    client.timeline().collect()
    with pytest.raises(AuthenticationError, match="Authentication Required"):
        client.fetch("https://api.bsky.app/xrpc/app.bsky.feed.getTimeline")
    client.timeline().collect()
    # A full URL stays on its host and never gets the token, so it is not
    # sent again. The token is not thrown away over it either: the last
    # request reused the first one.
    assert [request.url for request in transport.requests] == [
        SERVICE + "com.atproto.server.createSession",
        SERVICE + "app.bsky.feed.getTimeline",
        SEARCH + "app.bsky.feed.getTimeline",
        SERVICE + "app.bsky.feed.getTimeline",
    ]
    assert "Authorization" not in transport.requests[2].headers
    assert transport.requests[3].headers["Authorization"] == "Bearer access-1"


@pytest.mark.parametrize(
    ("status", "body", "error", "code"),
    [
        (
            400,
            {"error": "NotFound", "message": "Post not found: at://x"},
            NotFoundError,
            "NotFound",
        ),
        (
            400,
            {"error": "InvalidRequest", "message": "Profile not found"},
            NotFoundError,
            "InvalidRequest",
        ),
        (
            400,
            {"error": "InvalidRequest", "message": "Unable to resolve handle"},
            NotFoundError,
            "InvalidRequest",
        ),
        (
            400,
            {
                "error": "InvalidRequest",
                "message": "Invalid app.bsky.feed.getAuthorFeed params: integer too big "
                "(maximum 100, got 1000)",
            },
            BadRequestError,
            "InvalidRequest",
        ),
        (
            400,
            {"error": "BlockedByActor", "message": "Requester is blocked by actor"},
            ForbiddenError,
            "BlockedByActor",
        ),
        (
            501,
            {"error": "MethodNotImplemented", "message": "Method Not Implemented"},
            BadRequestError,
            "MethodNotImplemented",
        ),
        (
            401,
            {"error": "InvalidToken", "message": "Malformed token"},
            AuthenticationError,
            "InvalidToken",
        ),
    ],
)
def test_errors_are_told_apart_by_name(status, body, error, code):
    client, transport = offline(json_response(body, status))
    with pytest.raises(error, match=body["message"][:20]) as caught:
        client.fetch("app.bsky.feed.getAuthorFeed", params={"actor": "a.example"})
    assert type(caught.value) is error
    assert caught.value.status == status
    assert caught.value.code == code
    assert len(transport.requests) == 1


def test_a_suspended_account_is_missing_unless_it_is_the_sessions_own():
    # What the App View and the account's server answer, from Bluesky's own source.
    suspended = json_response(
        {"error": "AccountTakedown", "message": "Account has been suspended"}, 400
    )
    client, _ = offline(suspended)
    with pytest.raises(NotFoundError, match="suspended"):
        client.profile("a.example").collect()

    taken_down = {"error": "AccountTakedown", "message": "Account has been taken down"}
    client, transport = signed_in(
        session(), json_response(taken_down, 401), json_response(taken_down, 401)
    )
    with pytest.raises(AuthenticationError, match="taken down") as caught:
        client.profile("me.example").likes().skip_errors().collect()
    assert caught.value.code == "AccountTakedown"
    # The renewal is turned down for the same reason, and so would a login be.
    assert transport.requests[2].url == SERVICE + "com.atproto.server.refreshSession"
    assert len(transport.requests) == 3
    assert client.session["refreshJwt"] == "refresh-1"


def test_a_page_of_html_is_still_an_error():
    html = "<html><head><title>403 Forbidden</title></head><body>403</body></html>"
    client, _ = offline(json_response(text=html, status=403))
    with pytest.raises(AuthenticationError, match="getAuthorFeed needs credentials") as caught:
        client.profile("a.example").posts().collect()
    assert caught.value.status == 403
    assert caught.value.code is None


def test_a_server_error_is_retried_and_then_raised():
    broken = json_response(
        {"error": "InternalServerError", "message": "Internal Server Error"}, 500
    )
    client, transport = offline(broken, broken, broken, retry=Retry(attempts=2))
    with pytest.raises(ServerError, match="Internal Server Error"):
        client.profile("a.example").collect()
    assert len(transport.requests) == 3
    assert client._sleep.__self__.sleeps == [1.0, 2.0]


def test_throttling_waits_for_the_reset_time():
    client, transport = offline()
    throttled = json_response(
        {"error": "RateLimitExceeded", "message": "Rate Limit Exceeded"},
        429,
        {
            "ratelimit-limit": "3000",
            "ratelimit-policy": "3000;w=300",
            "ratelimit-remaining": "0",
            "ratelimit-reset": str(client._time() + 40),
        },
    )
    transport._queue.extend([throttled, json_response({"did": "did:plc:a"})])
    assert client.profile("a.example").collect() == [{"did": "did:plc:a"}]
    assert client._sleep.__self__.sleeps == [40.0]

    # Retry-After wins where the server sends it.
    client, transport = offline(
        json_response({"error": "RateLimitExceeded"}, 429, {"retry-after": "7"}),
        json_response({"did": "did:plc:a"}),
    )
    client.profile("a.example").collect()
    assert client._sleep.__self__.sleeps == [7.0]


def test_a_spent_allowance_holds_back_its_own_host_only():
    client, transport = signed_in(session())
    spent = {"ratelimit-remaining": "0", "ratelimit-reset": str(client._time() + 3)}
    transport._queue.extend(
        [
            json_response({"feed": []}, headers=spent),
            json_response({"did": "did:plc:a"}),
            json_response({"feed": []}),
        ]
    )
    client.timeline().collect()
    client.profile("a.example").collect()
    assert client._sleep.__self__.sleeps == []
    client.timeline().collect()
    assert client._sleep.__self__.sleeps == [3.0]


def test_a_search_that_moved_to_the_session_is_held_back_there(collect):
    throttled = json_response({"error": "RateLimitExceeded"}, 429, {"retry-after": "60"})
    client, transport = signed_in(session(), FEED_PAGE, REFUSED, throttled, max_wait=10)
    collect(client.timeline())
    with pytest.raises(RateLimitError):
        collect(client.search("cats"))
    assert len(transport.requests) == 4
    # The account's service is closed for a minute, and the host that the search left is not.
    with pytest.raises(RateLimitError, match="longer than the max wait"):
        collect(client.timeline())
    transport._queue.append(json_response({"posts": []}))
    assert client.fetch(SEARCH + "app.bsky.feed.searchPosts") == {"posts": []}
    assert len(transport.requests) == 5


def test_an_empty_page_with_a_cursor_is_not_the_end():
    # Recorded from getLists for bsky.app: nothing, a cursor, then the one list it shows.
    client, transport = offline(
        json_response({"lists": [], "cursor": "3mg4tzt7u3j2k"}),
        json_response({"lists": [{"uri": LIST}]}),
    )
    assert client.profile("bsky.app").lists(limit=5).collect() == [{"uri": LIST}]
    assert transport.requests[0].params == {"actor": "bsky.app", "limit": "5"}
    assert transport.requests[1].params["cursor"] == "3mg4tzt7u3j2k"

    # A cursor that comes back unchanged would otherwise never end.
    client, transport = offline(
        json_response({"lists": [], "cursor": "same"}),
        json_response({"lists": [], "cursor": "same"}),
    )
    assert client.profile("bsky.app").lists().collect() == []
    assert len(transport.requests) == 2


def test_replies_are_the_direct_replies_in_the_thread():
    stub = {"$type": "app.bsky.feed.defs#notFoundPost", "uri": "at://b/x/2", "notFound": True}
    thread = {
        "thread": {
            "$type": "app.bsky.feed.defs#threadViewPost",
            "post": {"uri": POST},
            "replies": [{"post": {"uri": "at://b/x/1"}}, stub, {"post": {"uri": "at://b/x/3"}}],
        }
    }
    client, transport = offline(json_response(thread), json_response({"likes": []}))
    replies = client.post(POST).replies(limit=2)
    assert replies.collect() == [{"post": {"uri": "at://b/x/1"}}, stub]
    assert transport.requests[0].url == PUBLIC + "app.bsky.feed.getPostThread"
    assert transport.requests[0].params == {"uri": POST, "depth": "1", "parentHeight": "0"}

    # Edges of a reply use the reply's own address. A stub has nothing to
    # follow, and Bluesky answers its address with NotFound.
    client, transport = offline(
        json_response(thread), *[json_response({"likes": []}) for _ in range(2)]
    )
    client.post(POST).replies().likes().collect()
    assert [request.params["uri"] for request in transport.requests[1:]] == [
        "at://b/x/1",
        "at://b/x/3",
    ]


def test_a_reply_deleted_between_runs_is_passed_over():
    def thread(*replies: Any) -> Any:
        return json_response({"thread": {"post": {"uri": POST}, "replies": list(replies)}})

    reply = {"post": {"uri": "at://b/x/1"}}
    likes = json_response({"likes": [{"actor": {"did": "did:plc:a"}}], "cursor": "c1"})
    client, _ = offline(thread(reply), likes)
    iterator = iter(client.post(POST).replies().likes())
    next(iterator)
    saved = iterator.checkpoint
    gone = {"$type": "app.bsky.feed.defs#notFoundPost", "uri": "at://b/x/1", "notFound": True}
    later = {"post": {"uri": "at://b/x/2"}}
    client, transport = offline(thread(gone, later), json_response({"likes": []}))
    assert client.post(POST).replies().likes().resume(saved).collect() == []
    assert [request.params["uri"] for request in transport.requests] == [POST, "at://b/x/2"]


def test_replies_of_replies_go_past_a_deleted_or_blocked_reply():
    gone = {"$type": "app.bsky.feed.defs#notFoundPost", "uri": "at://b/x/2", "notFound": True}
    blocked = {
        "$type": "app.bsky.feed.defs#blockedPost",
        "uri": "at://c/x/4",
        "blocked": True,
        "author": {"did": "did:plc:c"},
    }

    def answer(request: Request) -> Any:
        uri = request.params["uri"]
        if uri == POST:
            replies = [gone, {"post": {"uri": "at://b/x/1"}}, blocked]
            return json_response({"thread": {"post": {"uri": POST}, "replies": replies}})
        if uri == "at://b/x/1":
            deeper = [{"post": {"uri": "at://b/x/5"}}]
            return json_response({"thread": {"post": {"uri": uri}, "replies": deeper}})
        return json_response({"error": "NotFound", "message": f"Post not found: {uri}"}, 400)

    client, transport = offline()
    transport._handler = answer
    found = client.post(POST).replies().replies().collect()
    assert found == [{"post": {"uri": "at://b/x/5"}}]
    assert [request.params["uri"] for request in transport.requests] == [POST, "at://b/x/1"]
    # The stubs still come back from the first step.
    assert gone in client.post(POST).replies().collect()
    assert client.post(POST).replies().thread().collect() == [
        {"post": {"uri": "at://b/x/1"}, "replies": [{"post": {"uri": "at://b/x/5"}}]}
    ]


ROOT = "at://did:plc:a/app.bsky.feed.post/1"


def answer_to(parent: str, uri: str, root: str = ROOT) -> dict:
    """A post that answers ``parent``, in the thread that ``root`` starts."""
    record = {"text": "Made-up reply", "reply": {"parent": {"uri": parent}, "root": {"uri": root}}}
    return {"uri": uri, "author": {"did": "did:plc:b", "handle": "b.example"}, "record": record}


def first_post(uri: str) -> dict:
    return {"uri": uri, "author": {"did": "did:plc:a"}, "record": {"text": "Made-up post"}}


def hits(*posts: dict, cursor: str | None = None) -> Any:
    body = {"posts": list(posts), "hitsTotal": 40, "detectedQueryLanguages": []}
    return json_response({**body, "cursor": cursor} if cursor else body)


def methods(transport: MockTransport) -> list[str]:
    return [request.url.rsplit("/", 1)[-1] for request in transport.requests]


def test_a_conversation_is_every_reply_in_the_thread(collect):
    last, middle, first = (answer_to(ROOT, f"at://did:plc:b/x/{n}") for n in (3, 2, 1))
    last["record"]["reply"]["parent"]["uri"] = middle["uri"]
    client, transport = signed_in(hits(last, cursor="c1"), REFUSED, session(), hits(middle, first))
    assert collect(client.post(ROOT).conversation()) == [last, middle, first]
    start, refused, login, retried = transport.requests
    assert start.url == SEARCH + "app.bsky.feed.searchPostsV2"
    assert start.params == {
        "threadRootUri": ROOT,
        "allTime": "true",
        "sort": "recent",
        "limit": "100",
    }
    assert refused.url == start.url
    assert login.url == SERVICE + "com.atproto.server.createSession"
    assert retried.url == SERVICE + "app.bsky.feed.searchPostsV2"
    assert retried.params == {**start.params, "cursor": "c1"}


def test_a_conversation_without_credentials_ends_after_the_first_page(collect):
    replies = [answer_to(ROOT, f"at://did:plc:b/x/{n}") for n in range(3)]
    client, transport = offline(hits(*replies, cursor="c1"), REFUSED)
    with pytest.raises(AuthenticationError, match="pass identifier and app_password"):
        collect(client.post(ROOT).conversation().skip_errors())
    # A page can be short of hidden replies, so a small limit asks for a whole one too.
    client, transport = offline(hits(*replies, cursor="c1"), page_size=50)
    assert collect(client.post(ROOT).conversation(limit=3, params={"sort": "top"})) == replies
    (request,) = transport.requests
    assert (request.params["limit"], request.params["sort"]) == ("50", "top")


def test_an_empty_conversation_of_an_address_is_looked_up(collect):
    client, transport = offline(hits(), json_response({"posts": [first_post(ROOT)]}))
    assert collect(client.post(ROOT).conversation()) == []
    assert methods(transport) == ["app.bsky.feed.searchPostsV2", "app.bsky.feed.getPosts"]
    assert transport.requests[1].url == PUBLIC + "app.bsky.feed.getPosts"
    assert transport.requests[1].params == {"uris": [ROOT]}

    reply = answer_to("at://did:plc:b/x/1", "at://did:plc:b/app.bsky.feed.post/2")
    for skip in (False, True):
        client, _ = offline(hits(), json_response({"posts": [reply]}))
        query = client.post(reply["uri"]).conversation()
        if skip:
            assert collect(query.skip_errors()) == []
            continue
        with pytest.raises(NotFoundError, match="is a reply") as caught:
            collect(query)
        assert reply["uri"] in str(caught.value)
        assert ROOT in str(caught.value)

    client, _ = offline(hits(), json_response({"posts": []}))
    with pytest.raises(NotFoundError, match="no such post"):
        collect(client.post(ROOT).conversation())

    # A thread with replies starts at the post, whatever the pages after the first have.
    client, transport = offline(hits(cursor="c1"), hits())
    assert collect(client.post(ROOT).conversation()) == []
    assert methods(transport) == ["app.bsky.feed.searchPostsV2"] * 2


def test_conversations_of_an_accounts_posts_go_past_its_replies(collect, caplog):
    other = "at://did:plc:c/app.bsky.feed.post/9"
    unanswered = first_post("at://did:plc:a/app.bsky.feed.post/4")
    feed = [
        {"post": unanswered},
        {"post": answer_to(other, "at://did:plc:a/app.bsky.feed.post/3", other), "reply": {}},
        {
            "post": answer_to(other, "at://did:plc:b/app.bsky.feed.post/2", other),
            "reason": {"$type": "app.bsky.feed.defs#reasonRepost"},
        },
        {"post": first_post(ROOT)},
    ]
    found = answer_to(ROOT, "at://did:plc:b/app.bsky.feed.post/5")

    def answer(request: Request) -> Any:
        if request.url.endswith("getAuthorFeed"):
            return json_response({"feed": feed})
        return hits(found) if request.params["threadRootUri"] == ROOT else hits()

    client, transport = offline()
    transport._handler = answer
    conversations = client.profile("did:plc:a").posts().conversation()
    with pytest.raises(NotFoundError, match=f"first post of the thread, {other}"):
        collect(conversations)
    # What the feed says about a post is enough, so none is looked up.
    assert methods(transport) == ["app.bsky.feed.getAuthorFeed", "app.bsky.feed.searchPostsV2"]

    caplog.clear()
    assert collect(conversations.skip_errors().with_parent("of")) == [{**found, "of": ROOT}]
    assert len(caplog.messages) == 2
    assert all("is a reply" in message for message in caplog.messages)
    searched = [request.params.get("threadRootUri") for request in transport.requests[3:]]
    assert searched == [unanswered["uri"], ROOT]


def test_conversations_go_past_a_deleted_reply(collect):
    gone = {"$type": "app.bsky.feed.defs#notFoundPost", "uri": "at://b/x/2", "notFound": True}
    thread = json_response({"thread": {"post": {"uri": ROOT}, "replies": [gone]}})
    client, transport = offline(thread)
    assert collect(client.post(ROOT).replies().conversation()) == []
    assert methods(transport) == ["app.bsky.feed.getPostThread"]


def test_a_conversation_resumes_after_every_reply(mode):
    replies = [answer_to(ROOT, f"at://did:plc:b/x/{n}") for n in range(5)]

    def answer(request: Request) -> Any:
        if request.url.endswith("getPosts"):
            return json_response({"posts": [first_post(request.params["uris"][0])]})
        if request.params["threadRootUri"] != ROOT:
            return hits()
        start = int(request.params.get("cursor", 0))
        return hits(*replies[start : start + 2], cursor=str(start + 2) if start < 4 else None)

    client, transport = offline(page_size=2)
    transport._handler = answer

    async def stop(query: Query, count: int) -> tuple[list, Any]:
        iterator = aiter(query)
        return [await anext(iterator) for _ in range(count)], iterator.checkpoint

    for count in range(1, 6):
        query = client.post(ROOT).conversation()
        if mode == "sync":
            iterator = iter(query)
            taken, saved = [next(iterator) for _ in range(count)], iterator.checkpoint
            rest = query.resume(json.loads(json.dumps(saved))).collect()
        else:
            taken, saved = asyncio.run(stop(query, count))
            rest = asyncio.run(query.resume(json.loads(json.dumps(saved))).acollect())
        assert taken + rest == replies


def test_steps_follow_from_the_replies_of_a_conversation(collect):
    reply = answer_to(ROOT, "at://did:plc:b/app.bsky.feed.post/2")
    like = {"actor": {"did": "did:plc:c", "handle": "c.example"}}
    client, transport = offline(hits(reply), json_response({"likes": [like]}), hits(reply))
    assert collect(client.post(ROOT).conversation().likes()) == [like]
    assert transport.requests[1].params["uri"] == reply["uri"]
    (row,) = collect(client.post(ROOT).conversation().common())
    assert (row["id"], row["author"], row["text"]) == (reply["uri"], "b.example", "Made-up reply")


def test_addresses_are_taken_in_any_form():
    resolved = json_response({"did": "did:plc:a"})
    likes = json_response({"likes": []})
    client, transport = offline(resolved, likes, likes, likes)
    client.post("https://bsky.app/profile/A.example/post/3k").likes().collect()
    client.post("at://a.example/app.bsky.feed.post/3k").likes().collect()
    client.post("https://bsky.app/profile/did%3Aplc%3Ab/post/3k").likes().collect()
    lookup, *requests = transport.requests
    assert lookup.url == PUBLIC + "com.atproto.identity.resolveHandle"
    assert lookup.params == {"handle": "a.example"}
    # One lookup for the handle, none for the DID, and DIDs in every address sent on.
    assert [request.params["uri"] for request in requests] == [
        "at://did:plc:a/app.bsky.feed.post/3k",
        "at://did:plc:a/app.bsky.feed.post/3k",
        "at://did:plc:b/app.bsky.feed.post/3k",
    ]

    with pytest.raises(ConfigurationError, match="'3k' is not a Bluesky post"):
        client.post("3k")
    for wrong in ("https://bsky.app/profile/a.example", FEED, "https://example.com/a/b"):
        with pytest.raises(ConfigurationError, match="does not name one post"):
            client.post(wrong)
    with pytest.raises(ConfigurationError, match="does not name one feed"):
        client.feed(POST_URL)
    with pytest.raises(ConfigurationError, match="does not name one list"):
        client.list(FEED_URL)


def test_a_post_a_feed_and_a_list_by_address():
    post = {"uri": POST, "likeCount": 3}
    feed = {"view": {"uri": FEED, "displayName": "A feed"}, "isOnline": True, "isValid": True}
    listed = {"uri": LIST, "name": "A list"}
    client, transport = offline(
        json_response({"posts": [post]}),
        json_response(feed),
        json_response({"list": listed, "items": [{"subject": {"did": "did:plc:a"}}]}),
        json_response({"posts": []}),
    )
    assert client.post(POST).collect() == [post]
    assert client.feed(FEED).collect() == [feed]
    assert client.list(LIST).collect() == [listed]
    with pytest.raises(NotFoundError, match="no such post"):
        client.post(POST).collect()
    assert [(request.url, request.params) for request in transport.requests] == [
        (PUBLIC + "app.bsky.feed.getPosts", {"uris": [POST]}),
        (PUBLIC + "app.bsky.feed.getFeedGenerator", {"feed": FEED}),
        (PUBLIC + "app.bsky.graph.getList", {"list": LIST, "limit": "1"}),
        (PUBLIC + "app.bsky.feed.getPosts", {"uris": [POST]}),
    ]


def test_lookups_are_split_into_requests_of_25():
    handles = [f"user{number}.example" for number in range(60)]
    client, transport = offline(*[json_response({"profiles": []}) for _ in range(3)])
    client.profiles(handles).collect()
    assert [len(request.params["actors"]) for request in transport.requests] == [25, 25, 10]

    uris = [f"at://did:plc:a/app.bsky.feed.post/{number}" for number in range(30)]
    client, transport = offline(*[json_response({"posts": []}) for _ in range(2)])
    client.posts(uris).collect()
    assert [len(request.params["uris"]) for request in transport.requests] == [25, 5]


def test_posts_leave_out_what_cannot_be_found():
    client, transport = offline(
        json_response({"error": "InvalidRequest", "message": "Unable to resolve handle"}, 400),
        json_response({"posts": [{"uri": POST}]}),
    )
    found = client.posts(["https://bsky.app/profile/gone.example/post/3k", POST]).collect()
    assert found == [{"uri": POST}]
    assert transport.requests[1].params == {"uris": [POST]}


def test_any_list_can_be_paginated():
    client, transport = offline(
        json_response(
            {"subject": {"did": "did:plc:a"}, "followers": [{"did": "1"}], "cursor": "c"}
        ),
        json_response({"subject": {"did": "did:plc:a"}, "followers": [{"did": "2"}]}),
        json_response({"detectedQueryLanguages": ["ja"], "posts": [{"uri": "at://a/x/1"}]}),
        json_response({"cids": ["bafy1", "bafy2"]}),
        json_response(PROFILE),
        json_response({"thread": {"post": {"uri": POST}}}),
        json_response({"detectedQueryLanguages": [], "posts": [{"uri": "at://a/x/2"}]}),
        json_response({"posts": [{"uri": "at://a/x/3"}], "detectedQueryLanguages": []}),
        json_response({"posts": [], "detectedQueryLanguages": ["ja"]}),
    )
    followers = client.paginate("app.bsky.graph.getFollowers", params={"actor": "a.example"})
    assert followers.collect() == [{"did": "1"}, {"did": "2"}]
    assert transport.requests[1].params == {"actor": "a.example", "cursor": "c"}
    hits = client.paginate("/xrpc/app.bsky.feed.searchPostsV2", params={"query": "x"})
    assert hits.collect() == [{"uri": "at://a/x/1"}]
    assert transport.requests[2].url == SEARCH + "app.bsky.feed.searchPostsV2"
    assert client.paginate("com.atproto.sync.listBlobs").collect() == ["bafy1", "bafy2"]
    # Something that is not a list comes back whole, arrays inside it and all.
    one = client.paginate("app.bsky.actor.getProfile", params={"actor": "a.example"})
    assert one.collect() == [PROFILE]
    thread = client.paginate("app.bsky.feed.getPostThread", params={"uri": POST})
    assert thread.collect() == [{"thread": {"post": {"uri": POST}}}]
    # The items are the array with objects in it, wherever an empty one stands.
    for uri in ("at://a/x/2", "at://a/x/3"):
        assert client.paginate("app.bsky.feed.searchPostsV2").collect() == [{"uri": uri}]
    assert client.paginate("app.bsky.feed.searchPostsV2").collect() == []


def test_the_likes_of_any_account_are_listed_at_its_own_server(collect):
    def like(number: int) -> dict:
        subject = {"uri": f"at://did:plc:b/app.bsky.feed.post/{number}", "cid": f"bafy{number}"}
        return {
            "uri": f"at://did:plc:a/app.bsky.feed.like/{number}",
            "cid": f"bafylike{number}",
            "value": {"$type": "app.bsky.feed.like", "subject": subject, "createdAt": "2026-12-01"},
        }

    client, transport = signed_in(
        session(),
        FEED_PAGE,
        json_response({"records": [like(3), like(2)], "cursor": "2"}),
        json_response({"records": [like(1)], "cursor": "1"}),
        json_response({"records": []}),
    )
    client.timeline().collect()
    url = "https://server.example/xrpc/com.atproto.repo.listRecords"
    params = {"repo": "did:plc:a", "collection": "app.bsky.feed.like"}
    assert collect(client.paginate(url, params=params)) == [like(3), like(2), like(1)]
    asked = transport.requests[2:]
    assert [(request.url, request.params.get("cursor")) for request in asked] == [
        (url, None),
        (url, "2"),
        (url, "1"),
    ]
    assert all("Authorization" not in request.headers for request in asked)


def test_call_sends_each_operation_to_the_host_that_answers_it():
    def operation(name: str, *parameters: str) -> dict:
        listed = [{"name": p, "in": "query", "schema": {"type": "string"}} for p in parameters]
        return {"get": {"operationId": name, "parameters": listed}}

    spec = {
        "openapi": "3.1.0",
        "servers": [{"url": "https://public.api.bsky.app"}],
        "paths": {
            "/xrpc/app.bsky.graph.getFollows": operation("app.bsky.graph.getFollows", "actor"),
            "/xrpc/app.bsky.feed.searchPosts": operation("app.bsky.feed.searchPosts", "q"),
            "/xrpc/app.bsky.feed.getTimeline": operation("app.bsky.feed.getTimeline", "cursor"),
        },
    }
    client, transport = signed_in(
        json_response({"follows": [{"did": "1"}], "cursor": "c"}),
        json_response({"follows": [{"did": "2"}]}),
        json_response({"posts": []}),
        session(),
        FEED_PAGE,
        spec=spec,
    )
    assert len(client.call("app.bsky.graph.getFollows", actor="a.example").collect()) == 2
    client.call("app.bsky.feed.searchPosts", q="cats").collect()
    client.call("app.bsky.feed.getTimeline").collect()
    assert [request.url for request in transport.requests] == [
        PUBLIC + "app.bsky.graph.getFollows",
        PUBLIC + "app.bsky.graph.getFollows",
        SEARCH + "app.bsky.feed.searchPosts",
        SERVICE + "com.atproto.server.createSession",
        SERVICE + "app.bsky.feed.getTimeline",
    ]


def test_edges_use_the_right_ids():
    client, transport = offline(
        json_response({"likes": [{"actor": {"did": "did:plc:liker"}, "createdAt": "now"}]}),
        json_response({"feed": []}),
    )
    client.post(POST).likes().posts(limit=1, include_pins=True).collect()
    assert transport.requests[1] == Request(
        "GET",
        PUBLIC + "app.bsky.feed.getAuthorFeed",
        {
            "limit": 1,
            "actor": "did:plc:liker",
            "filter": "posts_with_replies",
            "includePins": True,
        },
        transport.requests[1].headers,
    )

    member = {"uri": "at://did:plc:a/app.bsky.graph.listitem/1", "subject": {"did": "did:plc:m"}}
    client, transport = offline(
        json_response({"list": {"uri": LIST}, "items": [member]}),
        json_response({"follows": []}),
    )
    client.list(LIST).members().following().collect()
    assert transport.requests[0].params == {"list": LIST, "limit": "100"}
    assert transport.requests[1].params["actor"] == "did:plc:m"


def feed_item(key: str, created: str, indexed: str, reposted: str | None = None) -> dict:
    item: dict = {"post": {"uri": key, "indexedAt": indexed, "record": {"createdAt": created}}}
    if reposted:
        kind = "app.bsky.feed.defs#reasonRepost"
        item["reason"] = {"$type": kind, "indexedAt": reposted}
    return item


@pytest.mark.parametrize(
    ("created", "indexed"),
    [
        # An imported post has an old date of its own.
        ("2019-01-01T00:00:00Z", "2026-12-30T00:00:00Z"),
        ("2030-01-01T00:00:00Z", "2019-01-01T00:00:00Z"),
    ],
)
def test_since_goes_by_the_dates_that_bluesky_sorts_by(created, indexed, collect):
    feed = [
        # The clock of whoever posted it was wrong.
        feed_item("ahead", "2030-01-01T00:00:00Z", "2026-12-30T00:00:00.123Z"),
        feed_item("old but reposted", "2023-05-01T00:00:00Z", "2023-05-01T00:00:00Z", DAY + "Z"),
        feed_item("no date", "soon", DAY + "Z"),
        feed_item("late", DAY + "+00:00", "2026-12-29T00:00:00Z"),
        feed_item("older", created, indexed),
        feed_item("never reached", DAY + "Z", DAY + "Z"),
    ]
    client, _ = offline(json_response({"feed": feed}))
    posts = collect(client.profile("a.example").posts(since=DAY))
    assert [item["post"]["uri"] for item in posts] == [
        "ahead",
        "old but reposted",
        "no date",
        "late",
    ]


def test_a_pinned_post_does_not_end_the_list_at_since(collect):
    old = "2023-05-01T00:00:00Z"
    pin = {**feed_item("pinned", old, old), "reason": {"$type": "app.bsky.feed.defs#reasonPin"}}
    feed = [pin, feed_item("new", DAY + "Z", DAY + "Z"), feed_item("old", old, old)]
    client, transport = offline(json_response({"feed": feed, "cursor": "more"}))
    posts = collect(client.profile("a.example").posts(since=DAY, include_pins=True))
    assert [item["post"]["uri"] for item in posts] == ["pinned", "new"]
    assert len(transport.requests) == 1


def test_query_types():
    client = Bluesky("me.example", "the-app-password")
    assert isinstance(client.profile("a.example"), Profiles)
    assert isinstance(client.profiles(["a.example"]).followers().following(), Profiles)
    assert isinstance(client.search_profiles("a"), Profiles)
    assert isinstance(client.profile("a.example").posts(), Posts)
    assert isinstance(client.profile("a.example").likes(), Posts)
    assert isinstance(client.search("a").quotes().replies(), Posts)
    assert isinstance(client.post(POST).likes(), Profiles)
    assert isinstance(client.posts([POST]).reposts(), Profiles)
    assert type(client.post(POST).thread()) is Query
    assert isinstance(client.post(POST).conversation(), Posts)
    assert isinstance(client.timeline(), Posts)
    assert isinstance(client.profile("a.example").feeds(), Feeds)
    assert isinstance(client.feed(FEED).posts(), Posts)
    assert isinstance(client.profile("a.example").lists(), Lists)
    assert isinstance(client.list(LIST).members(), Profiles)
    assert isinstance(client.list(LIST).posts(), Posts)
