"""Pinterest.

The first half replays recordings of the production API, made on 2026-12-17
with a "production limited" test token of an application with Trial access.
``pytest --record -k pinterest`` makes them again; such tokens last 24 hours.
API v5 reads nothing but the token owner's account, so every profile, board
and pin in the recordings is the maintainer's, and ``ANONYMISE`` replaces
all of them with stand-ins. The anonymiser keeps whatever a test asks for by
id, so the tests find their ids by listing boards or pins first.

Recording needs an account with at least two boards that hold two pins each.
The account used has no board sections, so the two tests that need sections
replay cassettes written by hand.

The second half uses hand-written responses for what cannot be recorded on
demand.
"""

from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlsplit

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    Query,
    QuotaExceededError,
    RateLimitError,
    Request,
    Retry,
    ServerError,
)
from socialreaper.platforms.pinterest import Boards, Pins, Pinterest, Sections
from socialreaper.testing import (
    Cassette,
    MockTransport,
    instant,
    json_response,
)

from .anonymiser import Anonymiser, Rule

#: A public pin and a public board of Pinterest's own account.
OFFICIAL_PIN = "424605071146550023"
OFFICIAL_BOARD = "424605139808134314"
#: The board in the hand-written cassettes of the tests that need sections.
BOARD = "549755885175"
MISSING = "1"

API = "https://api.pinterest.com/v5"

#: The sizes Pinterest gives each pin's image in.
IMAGE_SIZES = ("150x150", "400x300", "600x", "1200x")
#: Pinterest serves images from hosts under this domain.
IMAGE_DOMAIN = "pinimg.com"


class PinterestAnonymiser(Anonymiser):
    """An :class:`Anonymiser` that also does what its rules cannot say.

    ``Rule.urls`` leaves a list of links as it is, and its stand-ins keep the
    host of the link they replace, which for the account's website or a
    pinned page can be enough to say whose it is. This replaces each link in
    a board's ``pin_thumbnail_urls``, and moves stand-in links that are not
    on one of Pinterest's image hosts to example.com.
    """

    def cassette(self, cassette: Cassette) -> None:
        super().cassette(cassette)
        for interaction in cassette.interactions:
            _relink(interaction["response"].get("json"))


def _stand_in_image(url: str) -> str:
    digest = hashlib.sha256(f"socialreaper:url:{url}".encode()).hexdigest()
    return f"https://i.{IMAGE_DOMAIN}/anonymised/{digest[:12]}.jpg"


def _relink(value: Any) -> None:
    if isinstance(value, list):
        for item in value:
            _relink(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "pin_thumbnail_urls" and isinstance(item, list):
                value[key] = [_stand_in_image(url) for url in item]
            elif isinstance(item, str) and "/anonymised/" in item:
                parts = urlsplit(item)
                if not (parts.hostname or "").endswith(f".{IMAGE_DOMAIN}"):
                    value[key] = parts._replace(netloc="example.com").geturl()
            else:
                _relink(item)


ANONYMISE = PinterestAnonymiser(
    Rule(
        # A page of a list. Its bookmark encodes the id of the last pin.
        lambda item: "items" in item and "bookmark" in item,
        ids=["bookmark"],
    ),
    Rule(
        # The token's own account.
        lambda item: "account_type" in item and "username" in item,
        ids=["id", "username"],
        handles=["username"],
        names=["business_name"],
        text=["about"],
        urls=["profile_image", "website_url"],
    ),
    Rule(
        # A board.
        lambda item: "privacy" in item and "owner" in item,
        ids=["id"],
        handles=["owner.username"],
        text=["name", "description"],
        urls=["media.image_cover_url"],
    ),
    Rule(
        # A board section.
        lambda item: set(item) == {"id", "name"},
        ids=["id"],
        text=["name"],
    ),
    Rule(
        # A pin, the account's own or one it saved from someone else.
        lambda item: "board_id" in item and "media" in item,
        ids=["id", "board_id", "board_section_id", "parent_pin_id"],
        handles=["board_owner.username"],
        text=["title", "description", "alt_text", "note"],
        urls=[
            "link",
            *(f"media.images.{size}.url" for size in IMAGE_SIZES),
            "media.cover_image_url",
            "media.video_url",
        ],
    ),
)

# The few operations these tests call, as Pinterest's description has them.
SPEC = {
    "openapi": "3.0.3",
    "info": {"title": "Pinterest REST API", "version": "5.32.0"},
    "servers": [{"url": API}],
    "paths": {
        "/boards/{board_id}/pins": {
            "get": {
                "operationId": "boards/list_pins",
                "summary": "List Pins on board",
                "parameters": [
                    {"name": "board_id", "in": "path", "required": True},
                    {"name": "creative_types", "in": "query", "schema": {"type": "array"}},
                    {"name": "pin_metrics", "in": "query"},
                    {"name": "bookmark", "in": "query"},
                    {"name": "page_size", "in": "query"},
                ],
            }
        },
        "/trends/keywords/{region}/top/{trend_type}": {
            "get": {
                "operationId": "trending_keywords/list",
                "summary": "List trending keywords",
                "parameters": [
                    {"name": "region", "in": "path", "required": True},
                    {"name": "trend_type", "in": "path", "required": True},
                    {"name": "limit", "in": "query"},
                ],
            }
        },
    },
}


@pytest.fixture
def pinterest(make_client) -> Pinterest:
    return make_client(Pinterest, anonymise=ANONYMISE, access_token="test-access-token")


def recorded_paths(client: Pinterest) -> list[str]:
    """The paths of the requests a replayed test could draw on."""
    cassette = client._transport.cassette
    return [i["request"]["url"].removeprefix(API) for i in cassette.interactions]


def a_board(pinterest: Pinterest, first) -> str:
    """The id of one of the account's boards."""
    return first(pinterest.boards(limit=1))["id"]


def test_me(pinterest, first):
    account = first(pinterest.me())
    assert account["account_type"] in ("BUSINESS", "PINNER")
    assert {"id", "username", "board_count", "pin_count", "follower_count"} <= account.keys()


def test_boards_follow_pages(pinterest, collect):
    boards = collect(pinterest.boards(limit=2, params={"page_size": 1}))
    assert len(boards) == 2
    assert len({board["id"] for board in boards}) == 2
    assert {"name", "privacy", "pin_count", "owner", "created_at"} <= boards[0].keys()


def test_board(pinterest, first):
    board_id = a_board(pinterest, first)
    board = first(pinterest.board(board_id))
    assert board["id"] == board_id
    assert {"name", "description", "privacy", "pin_count", "media"} <= board.keys()


def test_board_pins_skip_the_board_lookup(pinterest, first, collect, mode):
    board_id = a_board(pinterest, first)
    pins = collect(pinterest.board(board_id).pins(limit=2))
    assert len(pins) == 2
    assert all(pin["board_id"] == board_id for pin in pins)
    assert {"title", "link", "created_at", "media", "creative_type"} <= pins[0].keys()
    if mode == "sync" and hasattr(pinterest._transport, "cassette"):
        assert recorded_paths(pinterest) == ["/boards", f"/boards/{board_id}/pins"]


def test_board_sections_and_their_pins(pinterest, collect):
    sections = collect(pinterest.board(BOARD).sections())
    assert len(sections) >= 2
    assert all(section.keys() == {"board_id", "id", "name"} for section in sections)
    assert all(section["board_id"] == BOARD for section in sections)
    pins = collect(pinterest.board(BOARD).sections().pins().with_parent("section"))
    assert pins
    assert all(pin["board_id"] == BOARD for pin in pins)
    assert all(pin["board_section_id"] == pin["section"] for pin in pins)
    assert {pin["section"] for pin in pins} <= {section["id"] for section in sections}


def test_boards_chain_to_pins(pinterest, collect):
    pins = collect(pinterest.boards(limit=2).pins(limit=2).with_parent("from_board"))
    assert 0 < len(pins) <= 4
    assert len({pin["from_board"] for pin in pins}) == 2
    assert all(pin["board_id"] == pin["from_board"] for pin in pins)


def test_boards_chain_to_sections_and_pins(pinterest, collect):
    pins = collect(pinterest.boards().sections().pins(limit=1))
    assert pins
    assert all(pin["board_section_id"] for pin in pins)
    assert len({pin["board_section_id"] for pin in pins}) == len(pins)


def test_pins_follow_pages(pinterest, collect):
    pins = collect(pinterest.pins(limit=5, params={"page_size": 2}))
    assert len(pins) == 5
    assert len({pin["id"] for pin in pins}) == 5
    assert {"board_id", "title", "link", "media", "is_owner"} <= pins[0].keys()


def test_pin(pinterest, first):
    pin_id = first(pinterest.pins(limit=1))["id"]
    pin = first(pinterest.pin(pin_id))
    assert pin["id"] == pin_id
    assert pin["media"]["media_type"] in ("image", "video", "multiple_images", "multiple_videos")
    assert {"board_id", "created_at", "title", "link"} <= pin.keys()


def test_missing_board_and_pin(pinterest, first):
    with pytest.raises(NotFoundError, match="Board not found") as caught:
        first(pinterest.board(MISSING))
    assert caught.value.code == 40
    with pytest.raises(NotFoundError, match="Pin not found") as caught:
        first(pinterest.pin(MISSING))
    assert caught.value.code == 50
    with pytest.raises(NotFoundError):
        first(pinterest.board(MISSING).pins())


def test_other_accounts_are_not_found(pinterest, first):
    # Both are public on the website. v5 answers as if they did not exist.
    with pytest.raises(NotFoundError, match="Pin not found"):
        first(pinterest.pin(OFFICIAL_PIN))
    with pytest.raises(NotFoundError, match="Board not found"):
        first(pinterest.board(OFFICIAL_BOARD).pins())


def test_a_bad_parameter(pinterest, first):
    with pytest.raises(BadRequestError, match="must be one of") as caught:
        first(pinterest.pins(filter="nonsense"))
    assert caught.value.status == 400
    assert caught.value.code == 1


def test_trending_keywords(pinterest, collect):
    trends = collect(pinterest.trending_keywords("US", "growing", limit=2))
    assert len(trends) == 2
    assert {"keyword", "pct_growth_wow", "pct_growth_yoy", "time_series"} <= trends[0].keys()
    assert all(0 <= value <= 100 for value in trends[0]["time_series"].values())


def test_generic_calls(make_client, fetch, collect):
    # The description is given here so that recording does not put all 3 MB
    # of the real one in the cassette.
    pinterest = make_client(
        Pinterest, fixed={"spec": SPEC}, anonymise=ANONYMISE, access_token="test-access-token"
    )
    assert "username" in fetch(pinterest, "user_account")
    boards = collect(pinterest.paginate("boards", params={"page_size": 1}, limit=2))
    assert len(boards) == 2
    board_id = boards[0]["id"]
    pins = collect(pinterest.call("boards/list_pins", board_id=board_id, page_size=2, limit=2))
    assert len(pins) == 2
    assert all(pin["board_id"] == board_id for pin in pins)


def test_resume_part_way_through(pinterest):
    query = pinterest.boards(limit=2, params={"page_size": 1}).pins(limit=2)
    everything = [pin["id"] for pin in query]
    assert len(everything) > 3
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(3)]
    rest = [pin["id"] for pin in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------

EMPTY = {"items": [], "bookmark": None}
# What v5 really answers for an expired, revoked, made-up or missing token,
# and what the sandbox answers for a production token.
EXPIRED = {"code": 2, "message": "Authentication failed.", "status": "failure"}
# The headers of a real answer, for boards, pins and the account.
WINDOWS = '100, 100;w=1;name="safety_net_app_id_user_id", 1000;w=60;name="org_read_app_id_user_id"'
# The example in release 5.13.0 of Pinterest's OpenAPI description.
THROTTLED = {
    "code": 8,
    "message": (
        "This request exceeded a rate limit. This can happen if the client exceeds one\n"
        "of the published rate limits within a short time window."
    ),
}


def offline(*responses, **options) -> tuple[Pinterest, MockTransport]:
    transport = MockTransport(list(responses))
    client = Pinterest("the-access-token", transport=transport, **options)
    instant(client)
    return client, transport


def sleeps(client: Pinterest) -> list[float]:
    return client._sleep.__self__.sleeps


def test_the_token_is_sent_as_a_bearer_header():
    client, transport = offline(json_response(EMPTY))
    client.boards(privacy="PUBLIC").collect()
    (request,) = transport.requests
    assert request.url == f"{API}/boards"
    assert request.params == {"page_size": "250", "privacy": "PUBLIC"}
    assert request.headers["Authorization"] == "Bearer the-access-token"


@pytest.mark.parametrize("token", ["", "  \n", None])
def test_a_missing_token_is_refused(token):
    with pytest.raises(ConfigurationError, match="access_token"):
        Pinterest(token)


def test_from_env():
    client = Pinterest.from_env(environ={"SOCIALREAPER_PINTEREST_ACCESS_TOKEN": "from-env"})
    assert client._auth.secrets() == ("from-env",)
    with pytest.raises(ConfigurationError, match="SOCIALREAPER_PINTEREST_ACCESS_TOKEN"):
        Pinterest.from_env(environ={})


def test_the_sandbox_has_its_own_host():
    client, transport = offline(json_response(EMPTY), json_response(EMPTY), sandbox=True, spec=SPEC)
    client.pins().collect()
    client.call("boards/list_pins", board_id="7").collect()
    assert [request.url for request in transport.requests] == [
        "https://api-sandbox.pinterest.com/v5/pins",
        "https://api-sandbox.pinterest.com/v5/boards/7/pins",
    ]


def test_parameters():
    client, transport = offline(*[json_response(EMPTY) for _ in range(4)])
    client.pins(
        limit=1000,
        filter="exclude_repins",
        creative_types=["REGULAR", "VIDEO"],
        include_protected=True,
        metrics=True,
    ).collect()
    assert transport.requests[0].params == {
        "page_size": "250",
        "pin_filter": "exclude_repins",
        "creative_types": ["REGULAR", "VIDEO"],
        "include_protected_pins": "true",
        "pin_metrics": "true",
    }
    # Parameters given by their API name go through unchanged and win.
    client.pins(
        limit=10,
        metrics=True,
        params={"page_size": 5, "pin_metrics": False, "domain": "example.com"},
    ).collect()
    assert transport.requests[1].params == {
        "page_size": "5",
        "pin_metrics": "false",
        "domain": "example.com",
    }
    client.board("7").pins(creative_types="IDEA", limit=3).collect()
    assert transport.requests[2] == Request(
        "GET",
        f"{API}/boards/7/pins",
        {"page_size": 3, "creative_types": ["IDEA"]},
        transport.requests[2].headers,
    )
    client.pin("9", metrics=True).collect()
    assert transport.requests[3].url == f"{API}/pins/9"
    assert transport.requests[3].params == {"pin_metrics": "true"}


def test_an_expired_token_is_an_authentication_error():
    client, transport = offline(
        json_response(EXPIRED, 401, {"x-pinterest-rid": "6824145621369966"})
    )
    with pytest.raises(AuthenticationError, match="Authentication failed") as caught:
        client.me().collect()
    assert caught.value.code == 2
    assert caught.value.response.headers["x-pinterest-rid"] == "6824145621369966"
    assert "the-access-token" not in str(caught.value)
    # There is nothing to renew the token with, so it is not tried again.
    assert len(transport.requests) == 1


def test_an_application_awaiting_approval_is_forbidden():
    body = {
        "code": 3,
        "message": "Your application consumer type is not supported, please contact support.",
    }
    client, _ = offline(json_response(body, 401))
    with pytest.raises(ForbiddenError, match="consumer type is not supported") as caught:
        client.me().collect()
    assert caught.value.status == 401
    assert caught.value.code == 3


def test_a_missing_scope_is_forbidden():
    # What the API answered on 2026-12-17 to search/pins with a test token.
    body = {
        "code": 3,
        "message": (
            "Your token does not have sufficient permissions to perform this operation. "
            "Please ensure your token is authorized with the correct set of scopes. "
            "Missing: ['boards:read_secret', 'pins:read_secret']"
        ),
    }
    client, transport = offline(json_response(body, 401, {"x-ratelimit-limit": WINDOWS}))
    with pytest.raises(ForbiddenError, match=r"Missing: \['boards:read_secret'") as caught:
        client.paginate("search/pins", params={"query": "tomato"}).collect()
    assert caught.value.status == 401
    assert caught.value.code == 3
    assert len(transport.requests) == 1


def test_a_restricted_feature_is_forbidden():
    # What the API answered on 2026-12-17 to search/partner/pins, the only
    # search of public pins, for an application with Trial access.
    body = {
        "code": 3,
        "message": "Your application does not have access to this restricted feature: pin_search",
    }
    client, _ = offline(json_response(body, 401))
    with pytest.raises(ForbiddenError, match="restricted feature: pin_search"):
        client.paginate(
            "search/partner/pins", params={"term": "tomato", "country_code": "US"}
        ).collect()


def test_personal_account_data_is_refused_and_not_retried():
    # The body in Pinterest's changelog entry for the rule that applies to
    # applications registered on or after 14 September 2026.
    body = {
        "code": 403,
        "message": "PINNER_DATA_ACCESS_DENIED",
        "detail": (
            "Your application does not have access to read pinner data. "
            "Your application must be approved for pinner data access."
        ),
    }
    client, transport = offline(json_response(body, 403))
    with pytest.raises(ForbiddenError, match="PINNER_DATA_ACCESS_DENIED: Your application"):
        client.board("7").pins().collect()
    assert len(transport.requests) == 1


def test_a_board_that_may_not_be_read_can_be_skipped():
    # The example in release 5.13.0 of Pinterest's OpenAPI description.
    refused = {"code": 29, "message": "You are not permitted to access that resource."}
    client, _ = offline(
        json_response({"items": [{"id": "1"}, {"id": "2"}]}),
        json_response(refused, 403),
        json_response({"items": [{"id": "p2", "board_id": "2"}]}),
    )
    with pytest.raises(ForbiddenError, match="not permitted") as caught:
        client.boards().pins().collect()
    assert caught.value.code == 29

    client, _ = offline(
        json_response({"items": [{"id": "1"}, {"id": "2"}]}),
        json_response(refused, 403),
        json_response({"items": [{"id": "p2", "board_id": "2"}]}),
    )
    assert client.boards().pins().skip_errors().collect() == [{"id": "p2", "board_id": "2"}]


def test_the_retired_v1_api_is_not_found():
    # What every /v1 path really answers now.
    client, _ = offline(json_response({"code": 11, "message": "API method not found."}, 404))
    with pytest.raises(NotFoundError, match="API method not found") as caught:
        client.fetch("https://api.pinterest.com/v1/me/")
    assert caught.value.code == 11


def test_throttling_waits_for_the_window_to_reset():
    headers = {
        "x-ratelimit-limit": WINDOWS,
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "7",
    }
    client, transport = offline(
        json_response(THROTTLED, 429, headers), json_response({"items": [{"id": "1"}]})
    )
    assert client.pins().collect() == [{"id": "1"}]
    assert sleeps(client) == [7.0]
    assert len(transport.requests) == 2


def test_throttling_without_a_reset_time_backs_off():
    client, _ = offline(json_response(THROTTLED, 429), json_response({"items": [{"id": "1"}]}))
    assert client.pins().collect() == [{"id": "1"}]
    assert sleeps(client) == [5.0]


def test_a_used_up_daily_allowance_is_not_waited_out():
    # Trial access is counted per day, so the window can be hours from resetting.
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "43200"}
    client, transport = offline(json_response(THROTTLED, 429, headers))
    with pytest.raises(QuotaExceededError, match="exceeded a rate limit") as caught:
        client.pins().collect()
    assert caught.value.retry_after == 43200
    assert caught.value.code == 8
    assert sleeps(client) == []
    assert len(transport.requests) == 1


def test_an_empty_window_delays_the_next_request():
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "3"}
    client, _ = offline(json_response(EMPTY, headers=headers), json_response(EMPTY))
    client.pins().collect()
    client.pins().collect()
    assert sleeps(client) == [3.0]


def test_an_empty_daily_window_fails_before_sending():
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "43200"}
    client, transport = offline(json_response(EMPTY, headers=headers))
    client.pins().collect()
    with pytest.raises(RateLimitError, match="longer than the max wait of 900 seconds"):
        client.pins().collect()
    assert len(transport.requests) == 1


def test_server_errors_are_retried():
    # What the API really answered to a token request with an unknown client id.
    broken = {
        "code": 12,
        "message": "Something went wrong on our end. Sorry about that.",
        "details": {"request_id": None},
    }
    client, _ = offline(json_response(broken, 500), json_response({"items": [{"id": "1"}]}))
    assert client.pins().collect() == [{"id": "1"}]
    assert sleeps(client) == [1.0]

    client, transport = offline(
        *[json_response(broken, 500) for _ in range(2)], retry=Retry(attempts=1)
    )
    with pytest.raises(ServerError, match="Something went wrong") as caught:
        client.pins().collect()
    assert caught.value.code == 12
    assert len(transport.requests) == 2


def test_trending_keywords_parameters():
    client, transport = offline(*[json_response({"trends": []}) for _ in range(2)])
    client.trending_keywords().collect()
    client.trending_keywords(
        "GB+IE", "monthly", limit=500, params={"interests": ["food_and_drinks"]}
    ).collect()
    assert client.trending_keywords(limit=0).collect() == []
    assert [request.url.removeprefix(API) for request in transport.requests] == [
        "/trends/keywords/US/top/growing",
        "/trends/keywords/GB%2BIE/top/monthly",
    ]
    assert transport.requests[0].params == {}
    assert transport.requests[1].params == {"limit": "50", "interests": ["food_and_drinks"]}


def test_trending_keywords_stopped_by_their_limit_continue_when_it_is_raised(tmp_path):
    keywords = [{"keyword": f"keyword {number}"} for number in range(1, 7)]

    def answer(request):
        return json_response({"trends": keywords[: int(request.params["limit"])]})

    transport = MockTransport(answer)
    client = Pinterest("the-access-token", transport=transport)
    progress = tmp_path / "progress.json"

    def run(limit: int) -> list[str]:
        query = client.trending_keywords(limit=limit).resumable(progress)
        return [trend["keyword"] for trend in query]

    assert run(2) == ["keyword 1", "keyword 2"]
    # The list has no pages: it is asked for again, and the keywords that came
    # before are passed over.
    assert run(4) == ["keyword 3", "keyword 4"]
    assert [request.params["limit"] for request in transport.requests] == ["2", "4"]
    transport.requests.clear()
    assert run(4) == []
    assert transport.requests == []
    assert run(10) == ["keyword 5", "keyword 6"]
    assert run(20) == []


def test_an_empty_page_with_a_bookmark_is_not_the_end():
    # Documented for the sandbox, which filters each page after fetching it.
    client, transport = offline(
        json_response({"items": [], "bookmark": "first"}),
        json_response({"items": [], "bookmark": "second"}),
        json_response({"items": [{"id": "1"}], "bookmark": None}),
    )
    assert client.boards().collect() == [{"id": "1"}]
    assert [request.params.get("bookmark") for request in transport.requests] == [
        None,
        "first",
        "second",
    ]


def test_the_last_page_may_leave_the_bookmark_out():
    client, transport = offline(
        json_response({"items": [{"id": "1"}], "bookmark": "more"}),
        json_response({"items": [{"id": "2"}]}),
    )
    assert [board["id"] for board in client.boards()] == ["1", "2"]
    assert len(transport.requests) == 2


def test_a_bookmark_that_repeats_ends_the_list():
    client, transport = offline(
        json_response({"items": [{"id": "1"}], "bookmark": "same"}),
        json_response({"items": [{"id": "2"}], "bookmark": "same"}),
    )
    assert [board["id"] for board in client.boards()] == ["1", "2"]
    assert len(transport.requests) == 2


def test_lists_that_are_not_in_an_envelope():
    client, _ = offline(
        json_response([{"username": "a"}, {"username": "b"}]),
        json_response({"trends": [{"keyword": "summer nails"}, {"keyword": "iced tea"}]}),
        json_response({"id": "1", "username": "a"}),
        json_response({"items": [{"id": "9"}]}),
    )
    assert len(client.paginate("user_account/businesses").collect()) == 2
    trends = client.paginate("trends/keywords/US/top/growing", params={"limit": 2}).collect()
    assert [trend["keyword"] for trend in trends] == ["summer nails", "iced tea"]
    assert client.paginate("user_account").collect() == [{"id": "1", "username": "a"}]
    assert client.paginate("conversion_tags").collect() == [{"id": "9"}]


def test_sections_carry_the_id_of_their_board():
    client, transport = offline(
        json_response({"items": [{"id": "s1", "name": "Salads"}, {"id": "s2", "name": "Drinks"}]}),
        json_response({"items": [{"id": "p1"}]}),
        json_response({"items": []}),
    )
    assert client.board("7").sections().collect()[0] == {
        "board_id": "7",
        "id": "s1",
        "name": "Salads",
    }

    client, transport = offline(
        json_response({"items": [{"id": "s1", "name": "Salads"}, {"id": "s2", "name": "Drinks"}]}),
        json_response({"items": [{"id": "p1"}]}),
        json_response({"items": []}),
    )
    assert client.board("7").sections(limit=2).pins(limit=4).collect() == [{"id": "p1"}]
    paths = [request.url.removeprefix(API) for request in transport.requests]
    assert paths == [
        "/boards/7/sections",
        "/boards/7/sections/s1/pins",
        "/boards/7/sections/s2/pins",
    ]
    assert [request.params["page_size"] for request in transport.requests] == ["2", "4", "4"]


def test_the_page_size_follows_the_client():
    client, transport = offline(*[json_response({"items": []}) for _ in range(4)], page_size=25)
    client.boards().collect()
    client.boards(limit=10).collect()
    # The API's own parameter goes through as given.
    client.boards(params={"page_size": 5}).collect()
    client.page_size = None
    client.boards().collect()
    sizes = [request.params["page_size"] for request in transport.requests]
    assert sizes == ["25", "10", "5", "250"]


def test_the_description_is_downloaded_without_the_token():
    def answer(request: Request):
        if request.url == Pinterest.openapi_url:
            return json_response(SPEC)
        return json_response({"trends": [{"keyword": "summer nails"}]})

    transport = MockTransport(answer)
    client = Pinterest("the-access-token", transport=transport)
    trends = client.call("trending_keywords/list", region="GB+IE", trend_type="growing").collect()
    assert trends == [{"keyword": "summer nails"}]
    download, request = transport.requests
    assert download.url.startswith("https://raw.githubusercontent.com/pinterest/api-description/")
    assert "Authorization" not in download.headers
    assert request.url == f"{API}/trends/keywords/GB%2BIE/top/growing"
    assert request.headers["Authorization"] == "Bearer the-access-token"


def test_query_types():
    client = Pinterest("token")
    assert isinstance(client.me(), Query)
    assert isinstance(client.boards(), Boards)
    assert isinstance(client.board("1"), Boards)
    assert isinstance(client.boards().pins(), Pins)
    assert isinstance(client.boards().sections(), Sections)
    assert isinstance(client.boards().sections().pins(), Pins)
    assert isinstance(client.pins(), Pins)
    assert isinstance(client.pin("1"), Pins)
    assert isinstance(client.trending_keywords(), Query)
