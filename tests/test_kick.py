"""Kick.

The first half replays recordings of the real API (``pytest --record -k kick``
makes them again). The streamers in livestream lists are replaced with
stand-ins by ``ANONYMISE`` before a recording is saved. The second half uses
hand-written responses for errors and quirks that cannot be recorded on demand.
"""

from __future__ import annotations

from typing import Any

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    Query,
    Response,
    Retry,
    ServerError,
)
from socialreaper.auth import BearerAuth, ClientCredentialsAuth
from socialreaper.platforms.kick import Categories, Channels, Kick, Livestreams, Users
from socialreaper.testing import MockTransport, instant, json_response

from .anonymiser import Anonymiser, Rule

# Kick's own accounts, by user id. Their channels have the slugs "kick" and "kickesports".
KICK = 6937907
KICKESPORTS = 204789
JUST_CHATTING = 15
CHESS = 68
MISSING_SLUG = "socialreaper-no-such-x9"
MISSING_ID = 999999999999

#: The categories list as Kick's Swagger document describes it, comma-separated arrays included.
SPEC: dict[str, Any] = {
    "swagger": "2.0",
    "host": "api.kick.com",
    "schemes": ["https"],
    "paths": {
        "/public/v2/categories": {
            "get": {
                "summary": "Get Categories",
                "parameters": [
                    {"name": "cursor", "in": "query", "type": "string"},
                    {"name": "limit", "in": "query", "type": "integer"},
                    {
                        "name": "name",
                        "in": "query",
                        "type": "array",
                        "items": {"type": "string"},
                        "collectionFormat": "csv",
                    },
                    {
                        "name": "tag",
                        "in": "query",
                        "type": "array",
                        "items": {"type": "string"},
                        "collectionFormat": "csv",
                    },
                    {
                        "name": "id",
                        "in": "query",
                        "type": "array",
                        "items": {"type": "integer", "format": "int64"},
                        "collectionFormat": "csv",
                    },
                ],
            }
        }
    },
}

ANONYMISE = Anonymiser(
    # A user, from the users endpoint.
    Rule(
        lambda item: "user_id" in item and "profile_picture" in item and "name" in item,
        ids=["user_id"],
        handles=["name"],
        urls=["profile_picture"],
        clear=["email"],
    ),
    # The broadcaster inside a livestream.
    Rule(
        lambda item: "username" in item and "profile_picture" in item,
        ids=["id"],
        handles=["username"],
        urls=["profile_picture"],
    ),
    # A livestream: it belongs to its broadcaster.
    Rule(
        lambda item: "broadcaster_user" in item,
        owner="broadcaster_user",
        ids=["id"],
        handles=["channel.slug"],
        text=["title"],
        urls=["thumbnail"],
        clear=["tags"],
    ),
    # A channel, or a livestream in the older list that is shaped like one.
    Rule(
        lambda item: "broadcaster_user_id" in item,
        ids=["broadcaster_user_id", "channel_id"],
        handles=["slug"],
        text=["stream_title", "channel_description"],
        urls=["banner_picture", "profile_picture", "thumbnail", "stream.thumbnail", "stream.url"],
        clear=["tags"],
    ),
    keep=[KICK, KICKESPORTS],
)


@pytest.fixture
def kick(make_client) -> Kick:
    return make_client(
        Kick, anonymise=ANONYMISE, client_id="test-client-id", client_secret="test-client-secret"
    )


def api_paths(client: Kick) -> list[str]:
    """The API paths in a test's recording, in order, without the token request."""
    cassette = client._transport.cassette
    urls = [interaction["request"]["url"] for interaction in cassette.interactions]
    return [url.split("/public/", 1)[1] for url in urls if "/public/" in url]


def test_channels_and_users(kick, first, collect):
    channel = first(kick.channel("kick"))
    assert channel["slug"] == "kick"
    assert channel["broadcaster_user_id"] == KICK
    assert {"channel_description", "stream", "stream_title", "category"} <= channel.keys()
    assert {"is_live", "viewer_count", "start_time"} <= channel["stream"].keys()

    user = first(kick.user(KICK))
    assert user["user_id"] == KICK
    assert {"name", "profile_picture"} <= user.keys()

    # Lookups of several leave out what does not exist.
    channels = collect(kick.channels(["kick", "kickesports", MISSING_SLUG]))
    assert sorted(found["slug"] for found in channels) == ["kick", "kickesports"]
    users = collect(kick.users([KICK, KICKESPORTS]))
    assert sorted(found["user_id"] for found in users) == sorted([KICK, KICKESPORTS])


def test_missing_channel_user_and_category(kick, first):
    with pytest.raises(NotFoundError, match="no such channel"):
        first(kick.channel(MISSING_SLUG))
    with pytest.raises(NotFoundError, match="no such user"):
        first(kick.user(MISSING_ID))
    with pytest.raises(NotFoundError):
        first(kick.category(999999999))


def test_an_account_by_id_goes_straight_to_its_edges(kick, collect, mode):
    (user,) = collect(kick.channel(id=KICK).users())
    assert user["user_id"] == KICK
    (channel,) = collect(kick.user(KICK).channels())
    assert channel["slug"] == "kick"
    # Kick's own channels are seldom on air, so these are usually empty.
    streams = collect(kick.channel(id=KICK).livestreams())
    streams += collect(kick.livestreams(broadcaster_user_id=[KICK, KICKESPORTS]))
    assert {stream["broadcaster_user"]["id"] for stream in streams} <= {KICK, KICKESPORTS}
    if mode == "sync" and hasattr(kick._transport, "cassette"):
        assert api_paths(kick) == [
            "v1/users",
            "v1/channels",
            "v1/users/livestreams",
            "v1/users/livestreams",
        ]


def test_categories_follow_pages_and_resume(kick, collect):
    kick.page_size = 2
    query = kick.categories(limit=3)
    categories = collect(query)
    everything = [category["id"] for category in categories]
    assert len(everything) == 3
    assert everything == sorted(set(everything))
    assert {"name", "thumbnail", "tags"} <= categories[0].keys()

    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(2)]
    rest = [category["id"] for category in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


def test_category_search_and_lookup(kick, first, collect):
    found = collect(kick.search_categories("chess", limit=3))
    assert len(found) == 3
    assert all("chess" in category["name"].lower() for category in found)
    # Kick's tag filter has no keyword: what it matches is not documented,
    # and this returns categories that do not list the tag.
    tagged = collect(kick.categories(limit=2, params={"tag": ["IRL"]}))
    assert 0 < len(tagged) <= 2
    assert all("tags" in category for category in tagged)
    category = first(kick.category(JUST_CHATTING))
    assert category["id"] == JUST_CHATTING
    assert category["name"] == "Just Chatting"


def test_categories_chain_to_livestreams(kick, collect):
    streams = collect(
        kick.categories(ids=[JUST_CHATTING, CHESS]).livestreams(limit=2).with_parent("category_id")
    )
    assert [stream["category_id"] for stream in streams].count(JUST_CHATTING) == 2
    assert len(streams) <= 4
    assert all(stream["category"]["id"] == stream["category_id"] for stream in streams)
    assert {
        "title",
        "language_code",
        "viewer_count",
        "started_at",
        "channel",
        "broadcaster_user",
    } <= streams[0].keys()


def test_livestreams_and_their_edges(kick, collect, mode):
    live = kick.livestreams(category_id=JUST_CHATTING, language="en", limit=2)
    categories = collect(live.users().livestreams().categories())
    assert [category["id"] for category in categories] == [JUST_CHATTING]

    categories = collect(kick.category(CHESS).livestreams(limit=2).channels().categories())
    assert [category["name"] for category in categories] == ["Chess"]
    if mode == "sync" and hasattr(kick._transport, "cassette"):
        assert api_paths(kick) == [
            "v2/livestreams",
            "v1/users",
            "v1/users/livestreams",
            "v2/categories",
            "v2/livestreams",
            "v1/channels",
            "v2/categories",
        ]


def test_stats_and_generic_calls(make_client, first, fetch, collect):
    kick = make_client(
        Kick,
        fixed={"spec": SPEC},
        anonymise=ANONYMISE,
        client_id="test-client-id",
        client_secret="test-client-secret",
    )
    assert first(kick.livestream_stats())["total_count"] > 0

    # Only the deprecated list sorts by viewers.
    body = fetch(kick, "/public/v1/livestreams", params={"sort": "viewer_count", "limit": 2})
    viewers = [stream["viewer_count"] for stream in body["data"]]
    assert len(viewers) == 2
    assert viewers == sorted(viewers, reverse=True)

    found = collect(
        kick.paginate("/public/v2/categories", params={"name": "chatting", "limit": 2}, limit=2)
    )
    # Names are matched from their start, so this does not find "Just Chatting".
    assert all(category["name"].lower().startswith("chatting") for category in found)

    # The description calls this list comma-separated; the server wants it repeated.
    pair = collect(kick.call("GET /public/v2/categories", id=[JUST_CHATTING, CHESS]))
    assert sorted(category["id"] for category in pair) == [JUST_CHATTING, CHESS]


# -- hand-written responses ----------------------------------------------------

TOKEN = json_response({"access_token": "app-token", "expires_in": 5184000, "token_type": "Bearer"})
UNAUTHORIZED = json_response({"data": {}, "message": "Unauthorized"}, 401)


def ok(data: Any, cursor: str | None = None) -> Response:
    body: dict[str, Any] = {"data": data, "message": "OK"}
    if cursor is not None:
        body["pagination"] = {"next_cursor": cursor}
    return json_response(body)


def offline(*responses: Response, **options: Any) -> tuple[Kick, MockTransport]:
    transport = MockTransport(list(responses))
    options.setdefault("min_interval", 0)
    client = Kick("the-client-id", "the-client-secret", transport=transport, **options)
    instant(client)
    return client, transport


def sleeps(client: Kick) -> list[float]:
    return client._sleep.__self__.sleeps


def path(request) -> str:
    return request.url.removeprefix("https://api.kick.com/public/")


def test_requests_carry_an_app_token():
    client, transport = offline(TOKEN, ok([{"slug": "someone"}]))
    client.channel("someone").collect()
    token_request, api_request = transport.requests
    assert token_request.method == "POST"
    assert token_request.url == "https://id.kick.com/oauth/token"
    assert token_request.data == {
        "grant_type": "client_credentials",
        "client_id": "the-client-id",
        "client_secret": "the-client-secret",
    }
    assert api_request.url == "https://api.kick.com/public/v1/channels"
    assert api_request.params == {"slug": "someone"}
    assert api_request.headers["Authorization"] == "Bearer app-token"


def test_a_supplied_access_token_is_used_as_it_is():
    transport = MockTransport([ok([{"slug": "someone"}])])
    client = Kick(access_token="user-token", transport=transport)
    client.channel("someone").collect()
    assert transport.requests[0].headers["Authorization"] == "Bearer user-token"


def test_credentials_and_arguments_are_checked():
    with pytest.raises(ConfigurationError):
        Kick()
    with pytest.raises(ConfigurationError):
        Kick("the-client-id")
    client = Kick("id", "secret")
    with pytest.raises(ConfigurationError):
        client.channel()
    with pytest.raises(ConfigurationError):
        client.channel("someone", id=1)
    for nothing in ("", [], [""]):
        with pytest.raises(ConfigurationError):
            client.search_categories(nothing)
    with pytest.raises(ConfigurationError):
        client.livestreams(category_id=1, broadcaster_user_id=2)


def test_from_env():
    environ = {"SOCIALREAPER_KICK_CLIENT_ID": "a", "SOCIALREAPER_KICK_CLIENT_SECRET": "b"}
    assert isinstance(Kick.from_env(environ=environ)._auth, ClientCredentialsAuth)
    environ = {"SOCIALREAPER_KICK_ACCESS_TOKEN": "c"}
    assert isinstance(Kick.from_env(environ=environ)._auth, BearerAuth)
    with pytest.raises(ConfigurationError):
        Kick.from_env(environ={})


def test_a_rejected_token_is_replaced_once():
    client, transport = offline(TOKEN, UNAUTHORIZED, TOKEN, ok([{"user_id": 1}]))
    assert client.user(1).collect() == [{"user_id": 1}]
    assert [request.url.rsplit("/", 1)[-1] for request in transport.requests] == [
        "token",
        "users",
        "token",
        "users",
    ]

    client, transport = offline(TOKEN, UNAUTHORIZED, TOKEN, UNAUTHORIZED)
    with pytest.raises(AuthenticationError, match="Unauthorized"):
        client.user(1).collect()
    assert len(transport.requests) == 4


def test_a_wrong_secret_is_an_authentication_error():
    refused = {"error": "invalid_client", "error_description": "Client authentication failed"}
    client, transport = offline(json_response(refused, 401))
    with pytest.raises(AuthenticationError, match="Client authentication failed") as caught:
        client.livestreams().collect()
    assert "the-client-secret" not in str(caught.value)
    assert len(transport.requests) == 1


def test_an_app_token_on_a_user_endpoint_is_forbidden_and_gets_no_new_token():
    # Kick answers an app token there exactly as it answers a bad token.
    client, transport = offline(TOKEN, UNAUTHORIZED)
    with pytest.raises(ForbiddenError, match="user access token"):
        client.fetch("/public/v1/kicks/leaderboard")
    assert len(transport.requests) == 2

    # With a token of the caller's own, the module cannot tell what is wrong with it.
    client = Kick(access_token="user-token", transport=MockTransport([UNAUTHORIZED]))
    with pytest.raises(AuthenticationError):
        client.fetch("/public/v1/kicks/leaderboard")


def test_a_bad_parameter():
    client, _ = offline(TOKEN, json_response({"data": {}, "message": "Invalid request"}, 400))
    with pytest.raises(BadRequestError, match="Invalid request") as caught:
        client.livestreams(limit=5000, language="bogus").collect()
    assert caught.value.status == 400


def test_missing_routes_and_objects():
    client, _ = offline(TOKEN, json_response({"message": "Not Found"}, 404))
    with pytest.raises(NotFoundError, match="Not Found"):
        client.fetch("/public/v1/nope")
    # The deprecated category endpoint puts the reason in "data".
    body = {"data": "category not found", "message": "Not found"}
    client, _ = offline(TOKEN, json_response(body, 404))
    with pytest.raises(NotFoundError, match="Not found: category not found"):
        client.fetch("/public/v1/categories/999999999")


def test_a_request_blocked_by_cloudflare():
    body = {"error": "Request blocked by security policy.", "reference": "af0f6626"}
    client, _ = offline(TOKEN, json_response(body, 403))
    with pytest.raises(ForbiddenError, match=r"security policy\. \(reference af0f6626\)"):
        client.livestreams().collect()


def test_a_server_error_is_retried_then_raised():
    # What an app outside an organisation gets from the Drops endpoint.
    failure = json_response({"data": {}, "message": "Internal server error"}, 500)
    client, transport = offline(TOKEN, failure, failure, retry=Retry(attempts=1))
    with pytest.raises(ServerError, match="Internal server error"):
        client.fetch("/public/v1/drops/claims")
    assert len(transport.requests) == 3


def test_throttling_waits_as_told_or_backs_off():
    # Kick's 429 was never seen while this was written. The body is the
    # envelope its description gives, and Retry-After is honoured if sent.
    throttled = {"data": {}, "message": "Too Many Requests"}
    client, _ = offline(
        TOKEN, json_response(throttled, 429, {"Retry-After": "7"}), ok({"total_count": 1})
    )
    assert client.livestream_stats().collect() == [{"total_count": 1}]
    assert sleeps(client) == [7.0]

    client, _ = offline(TOKEN, json_response(throttled, 429), json_response(throttled, 429), ok([]))
    assert client.livestreams().collect() == []
    assert sleeps(client) == [5.0, 10.0]


def test_requests_are_a_second_apart_by_default():
    client, _ = offline(TOKEN, ok([]), ok([]), min_interval=None)
    client.livestreams().collect()
    client.categories().collect()
    assert sleeps(client) == [1.0]


def test_pages_follow_the_cursor_until_it_is_empty():
    client, transport = offline(
        TOKEN,
        ok([{"id": 1}, {"id": 2}], cursor="Mw=="),
        ok([{"id": 3}], cursor=""),
        page_size=2,
    )
    assert [category["id"] for category in client.categories()] == [1, 2, 3]
    first_page, second_page = transport.requests[1:]
    assert first_page.params == {"limit": "2"}
    assert second_page.params == {"limit": "2", "cursor": "Mw=="}


def test_an_empty_page_ends_the_list_whatever_its_cursor():
    client, transport = offline(TOKEN, ok([], cursor="abc"))
    assert client.livestreams().collect() == []
    assert len(transport.requests) == 2


def test_the_page_size_follows_the_limit():
    def size(page_size: int | None = None, **arguments: Any) -> str:
        client, transport = offline(TOKEN, ok([]), page_size=page_size)
        client.livestreams(**arguments).collect()
        return transport.requests[1].params["limit"]

    assert size() == "1000"
    assert size(limit=5) == "5"
    assert size(limit=5000) == "1000"
    assert size(page_size=100) == "100"
    assert size(page_size=100, limit=5000) == "100"
    assert size(page_size=100, limit=5) == "5"
    assert size(page_size=5000) == "1000"


def test_filters_are_sent_as_repeated_parameters():
    client, transport = offline(TOKEN, ok([]), ok([]))
    client.livestreams(category_id=[15, 68], language="en", limit=3).collect()
    client.search_categories(["chess", "rust"], limit=3, params={"tag": "IRL"}).collect()
    assert path(transport.requests[1]) == "v2/livestreams"
    assert transport.requests[1].params == {
        "limit": "3",
        "category_id": ["15", "68"],
        "language_code": ["en"],
    }
    assert path(transport.requests[2]) == "v2/categories"
    assert transport.requests[2].params == {
        "limit": "3",
        "name": ["chess", "rust"],
        "tag": "IRL",
    }


def test_lookups_are_split_into_batches():
    def sizes(query: Query, field: str) -> list[int]:
        transport = query._client._transport
        query.collect()
        return [len(request.params[field]) for request in transport.requests[1:]]

    def client() -> Kick:
        return offline(TOKEN, *[ok([]) for _ in range(3)])[0]

    assert sizes(client().channels([f"slug-{n}" for n in range(120)]), "slug") == [50, 50, 20]
    assert sizes(client().channels(ids=range(120)), "broadcaster_user_id") == [50, 50, 20]
    assert sizes(client().users(range(120)), "id") == [50, 50, 20]
    assert sizes(client().livestreams(broadcaster_user_id=range(250)), "user_id") == [100, 100, 50]
    assert sizes(client().categories(ids=range(1, 61)), "id") == [25, 25, 10]


def test_more_categories_than_one_request_filters_by():
    client, transport = offline(TOKEN, ok([{"id": "a"}, {"id": "b"}]), ok([{"id": "c"}]))
    streams = client.livestreams(category_id=range(1, 31), limit=3).collect()
    assert [stream["id"] for stream in streams] == ["a", "b", "c"]
    assert [len(request.params["category_id"]) for request in transport.requests[1:]] == [25, 5]

    # A limit that the first group reaches leaves the later groups unasked.
    client, transport = offline(TOKEN, ok([{"id": "a"}, {"id": "b"}], cursor="next"))
    streams = client.livestreams(category_id=range(1, 31), limit=2).collect()
    assert [stream["id"] for stream in streams] == ["a", "b"]
    assert len(transport.requests) == 2


STREAMS = [
    {"id": "s1", "broadcaster_user": {"id": 11}, "channel": {"slug": "a"}, "category": {"id": 15}},
    {"id": "s2", "broadcaster_user": {"id": 22}, "channel": {"slug": "b"}, "category": {"id": 15}},
]


def test_edges_look_up_a_batch_in_one_request():
    for edge, lookup, field in [
        ("channels", "v1/channels", "broadcaster_user_id"),
        ("users", "v1/users", "id"),
    ]:
        client, transport = offline(TOKEN, ok(STREAMS, cursor=""), ok([{"found": True}]))
        assert getattr(client.livestreams(limit=2), edge)().collect() == [{"found": True}]
        assert path(transport.requests[2]) == lookup
        assert transport.requests[2].params == {field: ["11", "22"]}

    client, transport = offline(TOKEN, ok(STREAMS, cursor=""), ok([{"id": 15}]))
    assert client.livestreams(limit=2).categories().collect() == [{"id": 15}]
    assert transport.requests[2].params == {"id": ["15"]}

    channels = [{"broadcaster_user_id": 11}, {"broadcaster_user_id": 22}]
    client, transport = offline(TOKEN, ok(channels), ok(STREAMS))
    assert client.channels(["a", "b"]).livestreams().collect() == STREAMS
    assert path(transport.requests[2]) == "v1/users/livestreams"
    assert transport.requests[2].params == {"user_id": ["11", "22"]}


def test_categories_resume_when_their_channels_have_changed():
    # Channel n streams in category 100 + n.
    gone: set[int] = set()

    def answer(request) -> Response:
        if request.url.startswith("https://id.kick.com/"):
            return TOKEN
        if path(request) == "v1/channels":
            numbers = [int(slug.removeprefix("c")) for slug in request.params["slug"]]
            found = [number for number in numbers if number not in gone]
            return ok(
                [
                    {"slug": f"c{n}", "broadcaster_user_id": n, "category": {"id": 100 + n}}
                    for n in found
                ]
            )
        return ok([{"id": int(found)} for found in request.params["id"]])

    transport = MockTransport(answer)
    client = Kick("the-client-id", "the-client-secret", transport=transport)
    instant(client)
    query = client.channels([f"c{n}" for n in range(1, 31)]).categories()
    iterator = iter(query)
    assert [next(iterator)["id"] for _ in range(2)] == [101, 102]
    checkpoint = iterator.checkpoint
    iterator.close()

    # Without channel 3, channel 26 would move into the first batch of 25. The
    # categories still to come from that batch are known, so it is not made up again.
    gone.add(3)
    transport.requests.clear()
    resumed = [category["id"] for category in query.resume(checkpoint)]
    assert resumed == list(range(103, 131))
    asked = [len(r.params["id"]) for r in transport.requests if path(r) == "v2/categories"]
    assert asked == [23, 5]


def test_a_channel_that_is_off_air_has_no_category():
    off_air = {"broadcaster_user_id": 11, "category": {"id": 0, "name": "", "thumbnail": ""}}
    client, transport = offline(TOKEN, ok([off_air]))
    assert client.channel("a").categories().collect() == []
    assert len(transport.requests) == 2


def test_a_channel_by_id_is_still_fetched_for_its_category():
    on_air = {"broadcaster_user_id": 11, "category": {"id": 15}}
    client, transport = offline(TOKEN, ok([on_air]), ok([{"id": 15}]))
    assert client.channel(id=11).categories().collect() == [{"id": 15}]
    assert [path(request) for request in transport.requests[1:]] == ["v1/channels", "v2/categories"]


def test_category_livestreams_are_asked_for_per_category():
    client, transport = offline(TOKEN, ok([{"id": "s1"}], cursor=""))
    streams = client.category(15).livestreams(limit=5, language=["en", "es"]).collect()
    assert streams == [{"id": "s1"}]
    assert path(transport.requests[1]) == "v2/livestreams"
    assert transport.requests[1].params == {
        "limit": "5",
        "category_id": "15",
        "language_code": ["en", "es"],
    }


def test_call_repeats_list_parameters():
    client, transport = offline(TOKEN, ok([]), spec=SPEC)
    client.call("GET /public/v2/categories", id=[15, 68], name=["chess", "rust"]).collect()
    assert transport.requests[1].url == "https://api.kick.com/public/v2/categories"
    assert transport.requests[1].params == {"id": ["15", "68"], "name": ["chess", "rust"]}


def test_query_types():
    client = Kick("id", "secret")
    assert isinstance(client.channel("a"), Channels)
    assert isinstance(client.channels(["a"]).users(), Users)
    assert isinstance(client.user(1).channels(), Channels)
    assert isinstance(client.users([1]).livestreams(), Livestreams)
    assert isinstance(client.livestreams().categories(), Categories)
    assert isinstance(client.search_categories("chess").livestreams(), Livestreams)
    assert isinstance(client.category(1).livestreams().channels().categories(), Categories)
