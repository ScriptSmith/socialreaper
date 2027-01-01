"""Twitch.

The first half replays recordings of the real API (``pytest --record -k twitch``
makes them again). The streamers in top-stream lists and search results, and
the people who made clips, are replaced with stand-ins by ``ANONYMISE`` before
a recording is saved. The second half uses hand-written responses for errors
that cannot be recorded on demand.
"""

from __future__ import annotations

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    Request,
    Response,
)
from socialreaper.platforms.twitch import Clips, Games, Streams, Twitch, Users, Videos
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.util import listify

from .anonymiser import Anonymiser, Rule

TWITCHDEV = "141981764"
#: Twitch's own channel.
TWITCH = "12826"

ANONYMISE = Anonymiser(
    # A user.
    Rule(
        lambda item: "login" in item and "broadcaster_type" in item,
        ids=["id"],
        handles=["login"],
        names=["display_name"],
        text=["description"],
        urls=["profile_image_url", "offline_image_url"],
        clear=["email"],
    ),
    # A channel, from the channel endpoint or a channel search.
    Rule(
        lambda item: "broadcaster_login" in item,
        ids=["id", "broadcaster_id"],
        handles=["broadcaster_login"],
        names=["display_name", "broadcaster_name"],
        text=["title"],
        urls=["thumbnail_url"],
        clear=["tags"],
    ),
    # A clip belongs to the person who made it, not to the channel it shows.
    Rule(
        lambda item: "creator_id" in item,
        ids=["id", "creator_id"],
        names=["creator_name"],
        text=["title"],
        urls=["url", "embed_url", "thumbnail_url"],
    ),
    # Anything else of a user's: a stream, a video, a follower, a team member.
    Rule(
        lambda item: "user_login" in item,
        ids=["id", "user_id"],
        handles=["user_login"],
        names=["user_name"],
        text=["title", "description"],
        urls=["url", "thumbnail_url"],
        clear=["tags"],
    ),
    keep=[TWITCHDEV, TWITCH],
)


@pytest.fixture
def twitch(make_client) -> Twitch:
    return make_client(
        Twitch,
        anonymise=ANONYMISE,
        client_id="test-client-id",
        client_secret="test-client-secret",
    )


def api_requests(client: Twitch) -> list[dict]:
    """The recorded Helix requests a replayed test could draw on, without the token request."""
    cassette = client._transport.cassette
    return [i["request"] for i in cassette.interactions if "helix" in i["request"]["url"]]


def test_user(twitch, first):
    user = first(twitch.user("twitchdev"))
    assert user["id"] == TWITCHDEV
    assert user["login"] == "twitchdev"
    assert {"display_name", "description", "created_at", "broadcaster_type"} <= user.keys()


def test_users(twitch, collect):
    users = collect(twitch.users(["twitchdev", "twitch"], ids=[TWITCHDEV]))
    assert sorted(user["login"] for user in users) == ["twitch", "twitchdev", "twitchdev"]


def test_missing_user(twitch, first):
    with pytest.raises(NotFoundError, match="no such user"):
        first(twitch.user("socialreaper_no_such_user_x9"))
    # Batch lookups leave unknown users out.
    assert first(twitch.users(["socialreaper_no_such_user_x9"])) is None


def test_user_videos_follow_pages(twitch, collect):
    videos = collect(twitch.user("twitchdev").videos(type="upload", limit=5, params={"first": 2}))
    assert len(videos) == 5
    assert all(video["user_id"] == TWITCHDEV and video["type"] == "upload" for video in videos)
    assert len({video["id"] for video in videos}) == 5
    assert {"title", "url", "created_at", "duration", "view_count"} <= videos[0].keys()


def test_user_by_id_goes_straight_to_the_edge(twitch, collect, mode):
    videos = collect(twitch.user(id=TWITCHDEV).videos(limit=2))
    assert len(videos) == 2
    if mode == "sync" and hasattr(twitch._transport, "cassette"):
        assert [r["url"].rsplit("/", 1)[-1] for r in api_requests(twitch)] == ["videos"]


def test_user_channel_stream_and_emotes(twitch, collect):
    user = twitch.user(id=TWITCHDEV)
    (channel,) = collect(user.channels())
    assert channel["broadcaster_id"] == TWITCHDEV
    assert {"title", "game_name", "broadcaster_language", "tags"} <= channel.keys()
    assert isinstance(collect(user.streams()), list)
    assert isinstance(collect(user.emotes()), list)


def test_a_channel_without_a_schedule_has_no_broadcasts(twitch, collect):
    assert collect(twitch.user(id=TWITCHDEV).schedule()) == []


def test_game_and_its_streams(twitch, collect):
    (game,) = collect(twitch.game("Just Chatting"))
    assert game["name"] == "Just Chatting"
    streams = collect(twitch.game(id=game["id"]).streams(limit=3))
    assert len(streams) == 3
    assert all(stream["game_id"] == game["id"] for stream in streams)
    assert {"user_login", "viewer_count", "started_at", "language"} <= streams[0].keys()


def test_missing_game(twitch, first):
    with pytest.raises(NotFoundError, match="no such game"):
        first(twitch.game("socialreaper no such game x9"))


def test_top_games_chain_to_streams(twitch, collect):
    streams = collect(twitch.top_games(limit=2).streams(limit=2).with_parent("top_game_id"))
    assert len(streams) == 4
    assert len({stream["top_game_id"] for stream in streams}) == 2
    assert all(stream["game_id"] == stream["top_game_id"] for stream in streams)


def test_clips_in_a_date_range(twitch, collect):
    clips = collect(
        twitch.user(id=TWITCHDEV).clips(
            since="2024-01-01T00:00:00Z", until="2026-12-01T00:00:00Z", limit=3
        )
    )
    assert 0 < len(clips) <= 3
    assert all(clip["broadcaster_id"] == TWITCHDEV for clip in clips)
    assert all("2024-01-01" <= clip["created_at"] < "2026-12-01" for clip in clips)


def test_streams_look_up_their_users_in_one_request(twitch, collect):
    users = collect(twitch.streams(limit=4, language="en").users())
    assert 0 < len(users) <= 4
    assert all({"login", "broadcaster_type"} <= user.keys() for user in users)


def test_search(twitch, collect):
    channels = collect(twitch.search_channels("twitchdev", limit=3))
    assert 0 < len(channels) <= 3
    assert "broadcaster_login" in channels[0]
    categories = collect(twitch.search_categories("chess", limit=3))
    assert any("chess" in category["name"].lower() for category in categories)


def test_generic_calls(twitch, fetch, collect):
    body = fetch(twitch, "games/top", params={"first": 1})
    assert len(body["data"]) == 1
    games = collect(twitch.paginate("games/top", params={"first": 2}, limit=3))
    assert len(games) == 3


def test_resume_part_way_through(twitch):
    query = twitch.user(id=TWITCHDEV).videos(type="upload", limit=4, params={"first": 2})
    everything = [video["id"] for video in query]
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(3)]
    rest = [video["id"] for video in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------

TOKEN = json_response({"access_token": "app-token", "expires_in": 5000000, "token_type": "bearer"})


def offline(*responses, **options) -> tuple[Twitch, MockTransport]:
    transport = MockTransport(list(responses))
    client = Twitch("the-client-id", "the-client-secret", transport=transport, **options)
    instant(client)
    return client, transport


def test_requests_carry_the_token_and_the_client_id():
    client, transport = offline(TOKEN, json_response({"data": [{"id": "1"}]}))
    client.user("someone").collect()
    token_request, api_request = transport.requests
    assert token_request.url == "https://id.twitch.tv/oauth2/token"
    assert token_request.data == {
        "grant_type": "client_credentials",
        "client_id": "the-client-id",
        "client_secret": "the-client-secret",
    }
    assert api_request.url == "https://api.twitch.tv/helix/users"
    assert api_request.params == {"login": "someone"}
    assert api_request.headers["Authorization"] == "Bearer app-token"
    assert api_request.headers["Client-Id"] == "the-client-id"


def test_a_supplied_access_token_is_used_as_it_is():
    transport = MockTransport([json_response({"data": [{"id": "1"}]})])
    client = Twitch("the-client-id", access_token="user-token", transport=transport)
    client.user("someone").collect()
    assert transport.requests[0].headers["Authorization"] == "Bearer user-token"
    assert transport.requests[0].headers["Client-Id"] == "the-client-id"


def test_a_supplied_access_token_loses_the_whitespace_around_it():
    transport = MockTransport([json_response({"data": [{"id": "1"}]})])
    client = Twitch("the-client-id\n", access_token=" user-token\n", transport=transport)
    client.user("someone").collect()
    assert transport.requests[0].headers["Authorization"] == "Bearer user-token"
    assert transport.requests[0].headers["Client-Id"] == "the-client-id"


@pytest.mark.parametrize(
    ("client_id", "token"), [("the-client-id…", "user-token"), ("the-client-id", "user-tøken")]
)
def test_a_supplied_access_token_outside_ascii_is_refused_at_once(client_id, token):
    with pytest.raises(ConfigurationError, match="outside ASCII") as caught:
        Twitch(client_id, access_token=token)
    assert client_id not in str(caught.value)
    assert token not in str(caught.value)


def test_credentials_are_required():
    with pytest.raises(ConfigurationError):
        Twitch("the-client-id")
    with pytest.raises(ConfigurationError):
        Twitch("id", "secret").user()
    with pytest.raises(ConfigurationError):
        Twitch("id", "secret").game("a", id="1")


def test_clips_before_a_time_need_a_time_to_start_from():
    client, transport = offline(TOKEN, json_response({"data": []}), json_response({"data": []}))
    with pytest.raises(ConfigurationError, match="until needs since"):
        client.user(id="1").clips(until="2026-01-01")
    with pytest.raises(ConfigurationError, match="until needs since"):
        client.game(id="1").clips(until="2026-01-01")
    assert transport.requests == []
    client.user(id="1").clips(since="2025-12-01")
    client.game(id="1").clips(since="2025-12-01", until="2026-01-01").collect()
    params = transport.requests[-1].params
    assert (params["started_at"], params["ended_at"]) == (
        "2025-12-01T00:00:00Z",
        "2026-01-01T00:00:00Z",
    )

    # The same goes for the API's own names, which may be mixed with the arguments.
    with pytest.raises(ConfigurationError, match="until needs since"):
        client.user(id="1").clips(params={"ended_at": "2026-01-01T00:00:00Z"})
    client.user(id="1").clips(
        until="2026-01-01", params={"started_at": "2025-12-01T00:00:00Z"}
    ).collect()
    assert transport.requests[-1].params == {
        "broadcaster_id": "1",
        "started_at": "2025-12-01T00:00:00Z",
        "ended_at": "2026-01-01T00:00:00Z",
        "first": "100",
    }


def test_a_rejected_token_is_replaced_once():
    unauthorized = json_response(
        {"error": "Unauthorized", "status": 401, "message": "Invalid OAuth token"}, 401
    )
    client, transport = offline(TOKEN, unauthorized, TOKEN, json_response({"data": [{"id": "1"}]}))
    assert client.user("someone").collect() == [{"id": "1"}]
    assert [r.url.rsplit("/", 1)[-1] for r in transport.requests] == [
        "token",
        "users",
        "token",
        "users",
    ]

    client, transport = offline(TOKEN, unauthorized, TOKEN, unauthorized)
    with pytest.raises(AuthenticationError, match="Invalid OAuth token"):
        client.user("someone").collect()
    assert len(transport.requests) == 4


def test_a_wrong_secret_is_an_authentication_error():
    client, transport = offline(
        json_response({"status": 403, "message": "invalid client secret"}, 403)
    )
    with pytest.raises(AuthenticationError, match="invalid client secret") as caught:
        client.top_games().collect()
    assert "the-client-secret" not in str(caught.value)
    assert len(transport.requests) == 1


def test_a_missing_scope_is_forbidden_and_gets_no_new_token():
    body = {
        "error": "Unauthorized",
        "status": 401,
        "message": "Missing scope: channel:read:subscriptions or channel_subscriptions",
    }
    client, transport = offline(TOKEN, json_response(body, 401))
    with pytest.raises(ForbiddenError, match="Missing scope"):
        client.fetch("subscriptions", params={"broadcaster_id": "1"})
    assert len(transport.requests) == 2


def test_a_bad_parameter():
    body = {
        "error": "Bad Request",
        "status": 400,
        "message": 'The parameter "first" was malformed: the value must be less than or equal to 100',
    }
    client, _ = offline(TOKEN, json_response(body, 400))
    with pytest.raises(BadRequestError, match="malformed") as caught:
        client.streams(params={"first": 101}).collect()
    assert caught.value.status == 400


def test_throttling_waits_until_the_bucket_refills():
    client, transport = offline(TOKEN)
    clock = client._clock
    throttled = json_response(
        {"error": "Too Many Requests", "status": 429, "message": ""},
        429,
        {
            "Ratelimit-Limit": "800",
            "Ratelimit-Remaining": "0",
            "Ratelimit-Reset": str(clock() + 12),
        },
    )
    transport._queue.extend([throttled, json_response({"data": [{"id": "1"}]})])
    assert client.top_games().collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps == [12.0]


@pytest.mark.parametrize(
    ("remaining", "reset", "sleeps"),
    [
        # Throttled for another reason, with points left.
        ("790", 3, [5.0, 10.0]),
        (None, None, [5.0, 10.0]),
        # A reset that the local clock puts in the past.
        ("0", -30, [1.0, 10.0]),
    ],
)
def test_throttling_without_a_wait_to_go_by_backs_off(remaining, reset, sleeps):
    client, transport = offline(TOKEN)
    headers = {}
    if remaining is not None:
        headers["Ratelimit-Remaining"] = remaining
    if reset is not None:
        headers["Ratelimit-Reset"] = str(client._clock() + reset)
    body = {"error": "Too Many Requests", "status": 429, "message": ""}
    throttled = json_response(body, 429, headers)
    transport._queue.extend([throttled, throttled, json_response({"data": [{"id": "1"}]})])
    assert client.top_games().collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps == sleeps


def test_an_empty_bucket_delays_the_next_request():
    client, transport = offline(TOKEN)
    headers = {"Ratelimit-Remaining": "0", "Ratelimit-Reset": str(client._clock() + 3)}
    transport._queue.extend(
        [json_response({"data": []}, headers=headers), json_response({"data": []})]
    )
    client.top_games().collect()
    client.top_games().collect()
    assert client._sleep.__self__.sleeps == [3.0]


def test_a_cursor_on_the_last_page_costs_one_empty_request():
    # Twitch hands out a cursor with the last page of videos; the page after is empty.
    client, transport = offline(
        TOKEN,
        json_response({"data": [{"id": "v1"}, {"id": "v2"}], "pagination": {"cursor": "abc"}}),
        json_response({"data": [], "pagination": {"cursor": "abc"}}),
    )
    assert [v["id"] for v in client.user(id="1").videos()] == ["v1", "v2"]
    assert transport.requests[2].params["after"] == "abc"


def test_the_page_size_follows_the_client():
    client, transport = offline(TOKEN, *[json_response({"data": []}) for _ in range(5)])
    client.top_games().collect()
    client.user(id="1").schedule().collect()
    client.page_size = 10
    client.top_games().collect()
    client.top_games(limit=3).collect()
    client.user(id="1").schedule().collect()
    sizes = [request.params["first"] for request in transport.requests[1:]]
    assert sizes == ["100", "25", "10", "3", "10"]


def test_a_page_size_given_as_first_wins_everywhere():
    client, transport = offline(TOKEN, *[json_response({"data": []}) for _ in range(3)])
    client.streams(params={"first": 50}).collect()
    client.user(id="1").videos(params={"first": 5}).collect()
    client.user(id="1").schedule(limit=3, params={"first": 10}).collect()
    sizes = [request.params["first"] for request in transport.requests[1:]]
    assert sizes == ["50", "5", "10"]
    assert transport.requests[3].params == {"broadcaster_id": "1", "first": "10"}


def test_lookups_are_split_into_requests_of_100():
    ids = [str(number) for number in range(250)]
    client, transport = offline(TOKEN, *[json_response({"data": []}) for _ in range(3)])
    client.videos(ids).collect()
    sizes = [len(request.params["id"]) for request in transport.requests[1:]]
    assert sizes == [100, 100, 50]


def test_edges_use_the_right_ids():
    client, transport = offline(
        TOKEN,
        json_response(
            {"data": [{"id": "c1", "broadcaster_id": "b1", "creator_id": "u9", "game_id": "0"}]}
        ),
        json_response({"data": [{"id": "b1"}]}),
    )
    assert client.clip("c1").broadcasters().collect() == [{"id": "b1"}]
    assert transport.requests[2] == Request(
        "GET",
        "https://api.twitch.tv/helix/users",
        {"id": ["b1"]},
        transport.requests[2].headers,
    )
    # A clip with no game makes no games request at all.
    client, transport = offline(TOKEN, json_response({"data": [{"id": "c1", "game_id": "0"}]}))
    assert client.clip("c1").games().collect() == []
    assert len(transport.requests) == 2


def helix(request: Request) -> Response:
    """Two games with a video each, and the users who own the videos."""
    if request.url.endswith("/token"):
        return TOKEN
    path = request.url.removeprefix("https://api.twitch.tv/helix/")
    params = request.params
    if path == "games":
        games = {"7": "Chess", "8": "Go"}
        asked = [*listify(params.get("id")), *listify(params.get("name"))]
        return json_response(
            {"data": [{"id": id, "name": n} for id, n in games.items() if {id, n} & {*asked}]}
        )
    if path == "videos":
        game = {"v7": "7", "v8": "8"}
        wanted = [
            v for v, g in game.items() if v in params.get("id", "") or g == params.get("game_id")
        ]
        return json_response({"data": [{"id": v, "user_id": f"u{v[1:]}"} for v in wanted]})
    return json_response({"data": [{"id": id, "login": f"{id}-login"} for id in params["id"]]})


def test_the_only_user_takes_one_request(one):
    # Helix sends a cursor with some answers that have nothing after them.
    answer = json_response({"data": [{"id": "1", "login": "ada"}], "pagination": {"cursor": "x"}})
    transport = MockTransport([answer])
    twitch = Twitch(access_token="the-token", client_id="the-id", transport=transport)
    assert one(twitch.user("ada"))["id"] == "1"
    assert len(transport.requests) == 1


def test_games_by_name_or_id_and_their_videos():
    transport = MockTransport(helix)
    client = Twitch("the-client-id", "the-client-secret", transport=transport)
    instant(client)
    games = client.games(["Chess", "Nothing"], ids=[8])
    assert [game["id"] for game in games] == ["7", "8"]
    names, ids = transport.requests[1:]
    assert (names.params, ids.params) == ({"name": ["Chess", "Nothing"]}, {"id": ["8"]})

    videos = client.game("Chess").videos(limit=5, type="highlight", sort="views", period="week")
    assert isinstance(videos, Videos)
    assert [video["id"] for video in videos] == ["v7"]
    assert transport.requests[-1].params == {
        "game_id": "7",
        "type": "highlight",
        "sort": "views",
        "period": "week",
        "first": "5",
    }


def test_a_video_and_the_user_who_owns_it():
    transport = MockTransport(helix)
    client = Twitch("the-client-id", "the-client-secret", transport=transport)
    instant(client)
    assert client.video("v7").collect() == [{"id": "v7", "user_id": "u7"}]
    assert client.video("v7").users().collect() == [{"id": "u7", "login": "u7-login"}]
    assert transport.requests[-1].params == {"id": ["u7"]}
    with pytest.raises(NotFoundError, match="no such video"):
        client.video("v9").collect()


def test_the_users_who_are_streaming():
    client, transport = offline(
        TOKEN,
        json_response({"data": [{"id": "s1", "user_id": "u1"}, {"id": "s2", "user_id": "u2"}]}),
        json_response({"data": [{"id": "u1", "login": "one"}, {"id": "u2", "login": "two"}]}),
    )
    users = client.streams(limit=2).users()
    assert [user["login"] for user in users] == ["one", "two"]
    assert transport.requests[2].url == "https://api.twitch.tv/helix/users"
    assert transport.requests[2].params == {"id": ["u1", "u2"]}


def test_a_search_for_categories():
    game = {"id": "7", "name": "Made-up Chess"}
    client, transport = offline(TOKEN, json_response({"data": [game]}))
    assert client.search_categories("chess", limit=5).collect() == [game]
    assert transport.requests[1].url == "https://api.twitch.tv/helix/search/categories"
    assert transport.requests[1].params == {"query": "chess", "first": "5"}


def test_parameters_named_like_the_edges_own_are_sent_as_given():
    client, transport = offline(TOKEN, json_response({"data": []}))
    client.user(id="1").teams(params={"paged": True}).collect()
    assert transport.requests[1].params == {"broadcaster_id": "1", "paged": "true"}


def test_team_members_are_looked_up_as_users():
    team = {"id": "t1", "team_name": "staff", "users": [{"user_id": "1"}, {"user_id": "2"}]}
    client, transport = offline(
        TOKEN,
        json_response({"data": [team]}),
        json_response({"data": [{"id": "1", "login": "a"}, {"id": "2", "login": "b"}]}),
    )
    assert [user["login"] for user in client.team("staff").users()] == ["a", "b"]
    assert transport.requests[1].params == {"name": "staff"}
    assert transport.requests[2].params == {"id": ["1", "2"]}


def test_teams_of_a_channel_fetch_their_members_first():
    client, transport = offline(
        TOKEN,
        json_response({"data": [{"id": "t1", "team_name": "staff"}]}),
        json_response({"data": [{"id": "t1", "users": [{"user_id": "7"}]}]}),
        json_response({"data": [{"id": "7", "login": "g"}]}),
    )
    assert client.user(id="5").teams().users().collect() == [{"id": "7", "login": "g"}]
    paths = [
        request.url.removeprefix("https://api.twitch.tv/helix/")
        for request in transport.requests[1:]
    ]
    assert paths == ["teams/channel", "teams", "users"]


@pytest.mark.parametrize("sort", ["trending", "views"])
@pytest.mark.parametrize("of_the_api", [False, True])
def test_since_needs_videos_that_are_sorted_by_time(sort, of_the_api):
    options = {"params": {"sort": sort}} if of_the_api else {"sort": sort}
    client, transport = offline(TOKEN, json_response({"data": [{"id": "1"}]}))
    with pytest.raises(ConfigurationError, match=f"since cannot be combined with sort='{sort}'"):
        client.user(id="5").videos(**options, since="2026-12-28")
    assert transport.requests == []
    assert len(client.user(id="5").videos(**options).collect()) == 1
    assert transport.requests[1].params["sort"] == sort


def test_query_types():
    client = Twitch("id", "secret")
    assert isinstance(client.user("a"), Users)
    assert isinstance(client.user("a").videos(), Videos)
    assert isinstance(client.user("a").clips(), Clips)
    assert isinstance(client.search_channels("a"), Users)
    assert isinstance(client.top_games(), Games)
    assert isinstance(client.top_games().streams(), Streams)
    assert isinstance(client.streams().games(), Games)
    assert isinstance(client.clips(["a"]).creators(), Users)
