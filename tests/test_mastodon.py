"""Mastodon.

The first half replays recordings of mastodon.social (``pytest --record -k
mastodon`` makes them again). Accounts and statuses of members of the public
that come back in follower lists, hashtag timelines, trends and the like are
replaced with stand-ins by ``ANONYMISE`` before a recording is saved. That
instance has its public timeline switched off, so the cassette of
``test_timeline`` is written by hand.

The second half uses hand-written responses for errors, throttling and
pagination quirks that cannot be recorded on demand.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    Retry,
    ServerError,
)
from socialreaper.platforms.mastodon import Accounts, Links, Mastodon, Statuses, Tags
from socialreaper.testing import MockTransport, instant, json_response

from .anonymiser import Anonymiser, Rule

INSTANCE = "https://mastodon.social"
API = f"{INSTANCE}/api/v1"

#: The official @Mastodon account on mastodon.social.
MASTODON = "13179"
#: One of its statuses, with replies, boosts and favourites.
STATUS = "117762358651459689"
#: A status of its with one reply, and one that continues a thread of its own.
REPLIED_TO = "116936947417665320"
SELF_REPLY, SELF_REPLY_PARENT = "117083694767249113", "117083691112770390"
#: A status of GoToSocial's official account, which lives on another server.
REMOTE_STATUS = (
    "https://gts.superseriousbusiness.org/@gotosocial/statuses/01M9KA830PTCXNJWYDS8JHKPEN"
)

ANONYMISE = Anonymiser(
    Rule(
        lambda item: "acct" in item and "username" in item,
        ids=["id"],
        handles=["username", "acct"],
        names=["display_name"],
        text=["note", "avatar_description", "header_description"],
        urls=["url", "uri", "avatar", "avatar_static", "header", "header_static"],
        clear=["fields", "emojis"],
    ),
    Rule(
        lambda item: "content" in item and "account" in item,
        owner="account",
        ids=["id"],
        text=["content", "spoiler_text", "media_attachments.description"],
        urls=[
            "url",
            "uri",
            "media_attachments.url",
            "media_attachments.preview_url",
            "media_attachments.remote_url",
        ],
        clear=["emojis", "card"],
    ),
    keep=[MASTODON],
)


@pytest.fixture
def mastodon(make_client) -> Mastodon:
    return make_client(
        Mastodon, fixed={"instance_url": INSTANCE}, anonymise=ANONYMISE, access_token="test-token"
    )


@pytest.fixture
def pairs(make_client) -> Mastodon:
    """A client that asks for two items a page, so that few items make several pages."""
    return make_client(
        Mastodon,
        fixed={"instance_url": INSTANCE, "page_size": 2},
        anonymise=ANONYMISE,
        access_token="test-token",
    )


@pytest.fixture
def singles(make_client) -> Mastodon:
    """One item a page, for lists of other people's accounts and statuses."""
    return make_client(
        Mastodon,
        fixed={"instance_url": INSTANCE, "page_size": 1},
        anonymise=ANONYMISE,
        access_token="test-token",
    )


def recorded(client: Mastodon, path: str) -> list[dict]:
    """The parameters of the requests in the client's cassette whose URL ends with ``path``."""
    cassette = client._transport.cassette
    return [
        i["request"].get("params", {})
        for i in cassette.interactions
        if i["request"]["url"].endswith(path)
    ]


def test_account(mastodon, first):
    account = first(mastodon.account("@Mastodon@mastodon.social"))
    assert account["id"] == MASTODON
    assert account["acct"] == "Mastodon"
    assert {"display_name", "note", "followers_count", "statuses_count", "url"} <= account.keys()
    # An account on another server has the instance's own id and its home address.
    remote = first(mastodon.account("gotosocial@superseriousbusiness.org"))
    assert remote["acct"] == "gotosocial@superseriousbusiness.org"
    assert remote["url"].startswith("https://gts.superseriousbusiness.org/")
    assert recorded(mastodon, "/accounts/lookup")[0] == {"acct": "Mastodon"}


def test_missing_account(mastodon, first):
    with pytest.raises(NotFoundError, match="Record not found") as caught:
        first(mastodon.account("socialreaper_no_such_account_x9"))
    assert caught.value.status == 404
    assert caught.value.code is None


def test_account_statuses_follow_pages(pairs, collect):
    statuses = collect(pairs.account("Mastodon").statuses(exclude="replies, reposts", limit=3))
    assert len(statuses) == 3
    assert all(status["account"]["id"] == MASTODON for status in statuses)
    assert all(status["reblog"] is None for status in statuses)
    ids = [int(status["id"]) for status in statuses]
    assert ids == sorted(ids, reverse=True)
    assert len(set(ids)) == 3
    assert {"content", "created_at", "url", "replies_count", "reblogs_count"} <= statuses[0].keys()
    first_page, second_page = recorded(pairs, f"/accounts/{MASTODON}/statuses")
    assert first_page == {"exclude_replies": "true", "exclude_reblogs": "true", "limit": "2"}
    assert second_page == {**first_page, "max_id": statuses[1]["id"]}


def test_account_by_id_goes_straight_to_the_edge(mastodon, collect):
    following = collect(mastodon.account(id=MASTODON).following(limit=2))
    assert len(following) == 2
    assert all({"acct", "url", "followers_count"} <= account.keys() for account in following)
    assert [i["request"]["url"] for i in mastodon._transport.cassette.interactions] == [
        f"{API}/accounts/{MASTODON}/following"
    ]


def test_followers_page_by_a_cursor_that_is_not_an_account_id(singles, collect):
    followers = collect(singles.account(id=MASTODON).followers(limit=2))
    assert len(followers) == 2
    assert len({account["id"] for account in followers}) == 2
    first_page, second_page = recorded(singles, "/followers")
    assert first_page == {"limit": "1"}
    assert second_page["max_id"] not in {account["id"] for account in followers}


def test_status_and_who_interacted_with_it(mastodon, first, collect):
    query = mastodon.status(f"{INSTANCE}/@Mastodon/{STATUS}")
    status = first(query)
    assert status["id"] == STATUS
    assert status["account"]["id"] == MASTODON
    assert {"content", "visibility", "favourites_count", "reblogs_count"} <= status.keys()
    boosters = collect(query.reblogged_by(limit=2))
    fans = collect(query.favourited_by(limit=2))
    assert len(boosters) == 2
    assert len(fans) == 2
    assert all("acct" in account for account in boosters + fans)


def test_replies_and_ancestors(mastodon, collect):
    conversation = collect(mastodon.status(REPLIED_TO).conversation())
    assert conversation
    assert conversation[0]["in_reply_to_id"] == REPLIED_TO
    replies = collect(mastodon.status(REPLIED_TO).replies())
    assert replies == [r for r in conversation if r["in_reply_to_id"] == REPLIED_TO]
    ancestors = collect(mastodon.status(SELF_REPLY).ancestors())
    assert [status["id"] for status in ancestors] == [SELF_REPLY_PARENT]
    assert ancestors[0]["account"]["id"] == MASTODON


def test_a_status_on_another_server_is_resolved(mastodon, first):
    status = first(mastodon.status(REMOTE_STATUS))
    assert status["url"] == REMOTE_STATUS
    assert status["account"]["acct"] == "gotosocial@superseriousbusiness.org"
    # The id is the one this instance gave its copy.
    assert status["id"].isdigit()
    assert recorded(mastodon, "/api/v2/search") == [
        {"q": REMOTE_STATUS, "type": "statuses", "resolve": "true", "limit": "1"}
    ]


def test_hashtag_filters_survive_the_next_page(singles, collect):
    statuses = collect(singles.hashtag("#python", any=["django"], none="ai", limit=2))
    assert len(statuses) == 2
    for status in statuses:
        tags = {tag["name"].lower() for tag in status["tags"]}
        assert tags & {"python", "django"}
        assert "ai" not in tags
    first_page, second_page = recorded(singles, "/timelines/tag/python")
    assert first_page == {"any[]": ["django"], "none[]": ["ai"], "limit": "1"}
    assert second_page == {**first_page, "max_id": statuses[0]["id"]}


def test_timeline(pairs, collect):
    statuses = collect(pairs.timeline(local=True, limit=3))
    assert len(statuses) == 3
    assert all(status["visibility"] == "public" for status in statuses)
    first_page, second_page = recorded(pairs, "/timelines/public")
    assert first_page == {"local": "true", "limit": "2"}
    assert second_page == {**first_page, "max_id": statuses[1]["id"]}


def test_search_accounts(mastodon, collect, monkeypatch):
    monkeypatch.setattr("socialreaper.platforms.mastodon.SEARCH", 2)
    accounts = collect(mastodon.search_accounts("mastodon", limit=2))
    assert 0 < len(accounts) <= 2
    assert all(
        {"acct", "display_name", "followers_count"} <= account.keys() for account in accounts
    )


def test_search_statuses_page_by_offset(singles, collect, monkeypatch):
    monkeypatch.setattr("socialreaper.platforms.mastodon.SEARCH", 1)
    statuses = collect(singles.search_statuses("mastodon", account_id=MASTODON, limit=2))
    assert len(statuses) == 2
    assert len({status["id"] for status in statuses}) == 2
    assert all(status["account"]["id"] == MASTODON for status in statuses)
    first_page, second_page = recorded(singles, "/api/v2/search")
    assert first_page == {"q": "mastodon", "type": "statuses", "account_id": MASTODON, "limit": "1"}
    assert second_page == {**first_page, "offset": "1"}


def test_search_hashtags(mastodon, collect, monkeypatch):
    monkeypatch.setattr("socialreaper.platforms.mastodon.SEARCH", 2)
    tags = collect(mastodon.search_hashtags("mastodon", limit=2))
    assert 0 < len(tags) <= 2
    assert all("mastodon" in tag["name"].lower() for tag in tags)
    assert {"url", "history"} <= tags[0].keys()


def test_trending_tags_chain_to_statuses(mastodon, collect):
    statuses = collect(mastodon.trending_tags(limit=2).statuses(limit=1).with_parent("tag"))
    assert 0 < len(statuses) <= 2
    assert len({status["tag"] for status in statuses}) == len(statuses)
    for status in statuses:
        assert status["tag"].lower() in {tag["name"].lower() for tag in status["tags"]}


def test_trending_statuses(mastodon, collect):
    statuses = collect(mastodon.trending_statuses(limit=2))
    assert len(statuses) == 2
    assert all({"content", "account", "reblogs_count"} <= status.keys() for status in statuses)


def test_trending_links_and_the_statuses_that_share_them(mastodon, collect):
    statuses = collect(mastodon.trending_links(limit=1).statuses(limit=2).with_parent("link"))
    assert 0 < len(statuses) <= 2
    assert all({"content", "account"} <= status.keys() for status in statuses)
    (trending,) = mastodon._transport.cassette.interactions[0]["response"]["json"]
    assert {"url", "title", "history"} <= trending.keys()
    assert recorded(mastodon, "/timelines/link") == [{"url": trending["url"], "limit": "2"}]
    assert all(status["link"] == trending["url"] for status in statuses)


def test_directory_pages_by_offset(singles, collect):
    accounts = collect(singles.directory(local=True, limit=2))
    assert len(accounts) == 2
    assert all("@" not in account["acct"] for account in accounts)
    assert recorded(singles, "/directory") == [
        {"local": "true", "order": "active", "limit": "1"},
        {"local": "true", "order": "active", "limit": "1", "offset": "1"},
    ]


def test_generic_calls(mastodon, fetch, collect):
    tag = fetch(mastodon, "api/v1/tags/mastodon")
    assert tag["name"].lower() == "mastodon"
    tags = collect(mastodon.paginate("/api/v1/trends/tags", params={"limit": 1}, limit=2))
    assert len(tags) == 2
    assert recorded(mastodon, "/trends/tags")[1] == {"limit": "1", "offset": "1"}


def test_resume_part_way_through(pairs):
    query = pairs.trending_tags(limit=4)
    everything = [tag["name"] for tag in query]
    assert len(everything) == 4
    iterator = iter(query)
    taken = [next(iterator)["name"] for _ in range(3)]
    rest = [tag["name"] for tag in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------

HOME = "https://example.social"


def offline(
    *responses, access_token: str | None = None, **options
) -> tuple[Mastodon, MockTransport]:
    transport = MockTransport(list(responses))
    options.setdefault("min_interval", 0)
    client = Mastodon(HOME, access_token, transport=transport, **options)
    instant(client)
    return client, transport


def answering(handler, access_token: str | None = None) -> tuple[Mastodon, MockTransport]:
    transport = MockTransport(handler)
    client = Mastodon(HOME, access_token, transport=transport, min_interval=0)
    instant(client)
    return client, transport


def sleeps(client: Mastodon) -> list[float]:
    return client._sleep.__self__.sleeps


def link(path: str, **relations: str) -> dict[str, str]:
    """A ``Link`` header the way Mastodon writes it."""
    return {"Link": ", ".join(f'<{HOME}{path}?{q}>; rel="{rel}"' for rel, q in relations.items())}


def test_a_token_is_sent_as_a_bearer_header():
    client, transport = offline(json_response({"id": "1"}), access_token="user-token")
    assert client.account("someone").collect() == [{"id": "1"}]
    (request,) = transport.requests
    assert request.url == f"{HOME}/api/v1/accounts/lookup"
    assert request.params == {"acct": "someone"}
    assert request.headers["Authorization"] == "Bearer user-token"


def test_without_a_token_nothing_is_sent_in_its_place():
    client, transport = offline(json_response({"id": "1"}))
    client.account("someone").collect()
    assert "Authorization" not in transport.requests[0].headers


def test_the_instance_address():
    assert Mastodon("example.social")._base_url == "https://example.social"
    assert Mastodon(" https://Example.Social/about/ ")._base_url == "https://Example.Social"
    assert Mastodon("http://localhost:3000")._base_url == "http://localhost:3000"
    for address in ("", "ftp://example.social", "https://"):
        with pytest.raises(ConfigurationError, match="address of an instance"):
            Mastodon(address)


def test_from_env_needs_the_instance_and_takes_a_token():
    client = Mastodon.from_env(environ={"SOCIALREAPER_MASTODON_INSTANCE_URL": HOME})
    assert client._base_url == HOME
    assert not client._signed_in
    signed_in = Mastodon.from_env(
        environ={
            "SOCIALREAPER_MASTODON_INSTANCE_URL": HOME,
            "SOCIALREAPER_MASTODON_ACCESS_TOKEN": "user-token",
        }
    )
    assert signed_in._signed_in
    with pytest.raises(ConfigurationError, match="SOCIALREAPER_MASTODON_INSTANCE_URL"):
        Mastodon.from_env(environ={})


def test_several_accounts_by_name_and_by_id():
    numbers = [str(n) for n in range(50)]
    client, transport = offline(
        json_response({"id": "99", "acct": "ann"}),
        json_response([{"id": n} for n in sorted(numbers[:40]) if n != "7"]),
        json_response([{"id": n} for n in numbers[40:]]),
        json_response([{"id": "s1"}]),
    )
    query = client.accounts("@ann", ids=[*numbers, 3])
    found = [account["id"] for account in query]
    assert found == ["99", *(n for n in sorted(numbers[:40]) if n != "7"), *numbers[40:]]
    by_name, *by_id = transport.requests
    assert by_name.url.endswith("/api/v1/accounts/lookup")
    assert [request.url for request in by_id] == [f"{HOME}/api/v1/accounts"] * 2
    assert [request.params["id[]"] for request in by_id] == [numbers[:40], numbers[40:]]


def test_account_arguments():
    client, _ = offline()
    for arguments in ({}, {"account": "someone", "id": "1"}):
        with pytest.raises(ConfigurationError, match="an account name or an id"):
            client.account(**arguments)
    with pytest.raises(ConfigurationError, match="does not name one account"):
        client.account("https://example.social/about")
    with pytest.raises(ConfigurationError, match="not an account name"):
        client.account("@@")
    with pytest.raises(ConfigurationError, match="a name is empty"):
        client.account("@")


@pytest.mark.parametrize(
    "address",
    [
        "42",
        "https://example.social/@someone/42",
        "https://example.social/@someone@other.example/42",
        "https://example.social/users/someone/statuses/42",
        "https://EXAMPLE.social/@someone/42/embed",
    ],
)
def test_a_status_address_on_this_instance_is_read_for_its_id(address):
    client, transport = offline(json_response({"id": "42"}), json_response([]))
    assert client.status(address).reblogged_by().collect() == []
    assert [r.url for r in transport.requests] == [
        f"{HOME}/api/v1/statuses/42",
        f"{HOME}/api/v1/statuses/42/reblogged_by",
    ]


def test_a_status_address_on_another_server_needs_a_token():
    client, transport = offline()
    with pytest.raises(ConfigurationError, match="needs an access_token"):
        client.status("https://other.example/@someone/42")
    with pytest.raises(ConfigurationError, match="does not name one status"):
        client.status("https://example.social/@someone")
    assert transport.requests == []


def test_a_status_address_on_another_server_is_resolved_with_a_token():
    address = "https://other.example/@someone/42"
    client, transport = offline(
        json_response({"accounts": [], "statuses": [{"id": "900"}], "hashtags": []}),
        json_response([{"id": "7"}]),
        access_token="user-token",
    )
    assert client.status(address).favourited_by().collect() == [{"id": "7"}]
    search, favourites = transport.requests
    assert search.url == f"{HOME}/api/v2/search"
    assert search.params == {"q": address, "type": "statuses", "resolve": "true", "limit": "1"}
    # The edge uses the id this instance gave the status, not the one in the address.
    assert favourites.url == f"{HOME}/api/v1/statuses/900/favourited_by"

    client, _ = offline(
        json_response({"accounts": [], "statuses": [], "hashtags": []}), access_token="user-token"
    )
    with pytest.raises(NotFoundError, match="no status at that address"):
        client.status(address).collect()


def test_an_invalid_token_is_an_authentication_error():
    # Only endpoints that need a token answer like this; public ones ignore a token they do not know.
    client, _ = offline(
        json_response({"error": "The access token is invalid"}, 401), access_token="wrong"
    )
    with pytest.raises(AuthenticationError, match="The access token is invalid") as caught:
        client.fetch("api/v1/accounts/verify_credentials")
    assert caught.value.code is None
    assert "wrong" not in str(caught.value)

    client, _ = offline(
        json_response({"error": "The access token was revoked"}, 401), access_token="old-token"
    )
    with pytest.raises(AuthenticationError, match="revoked"):
        client.account("Mastodon").collect()


def test_a_closed_timeline_asks_for_a_user():
    # mastodon.social answers visitors with 422, not 401.
    client, transport = offline(
        json_response({"error": "This method requires an authenticated user"}, 422)
    )
    with pytest.raises(AuthenticationError, match="requires an authenticated user") as caught:
        client.timeline(local=True).collect()
    assert caught.value.status == 422
    assert transport.requests[0].params == {"local": "true", "limit": "40"}


def test_search_needs_a_token_to_page_or_resolve():
    body = {"error": "Search queries pagination is not supported without authentication"}
    client, _ = offline(json_response(body, 401))
    with pytest.raises(AuthenticationError, match="pagination is not supported"):
        client.search_accounts("mastodon", params={"offset": 40}).collect()


def test_a_missing_status_and_a_bad_parameter_and_a_missing_scope():
    client, _ = offline(json_response({"error": "Record not found"}, 404))
    with pytest.raises(NotFoundError, match="Record not found"):
        client.status("1").collect()

    body = {"error": "param is missing or the value is empty or invalid: q"}
    client, _ = offline(json_response(body, 400))
    with pytest.raises(BadRequestError, match="param is missing") as caught:
        client.search_accounts("").collect()
    assert caught.value.status == 400

    body = {"error": "This action is outside the authorized scopes"}
    client, _ = offline(json_response(body, 403), access_token="read-only")
    with pytest.raises(ForbiddenError, match="outside the authorized scopes"):
        client.fetch("api/v1/push/subscription")


def test_oauth_errors_keep_their_code():
    body = {
        "error": "invalid_grant",
        "error_description": "The provided authorization grant is invalid, expired, revoked.",
    }
    client, _ = offline(json_response(body, 400))
    with pytest.raises(BadRequestError, match="authorization grant is invalid") as caught:
        client.fetch("oauth/token", method="POST")
    assert caught.value.code == "invalid_grant"


def test_an_error_page_from_a_proxy_is_a_server_error():
    client, transport = offline(
        json_response(text="<html><h1>502 Bad Gateway</h1></html>", status=502),
        retry=Retry(attempts=0),
    )
    with pytest.raises(ServerError, match="502 Bad Gateway"):
        client.account("someone").collect()
    assert len(transport.requests) == 1


def test_throttling_waits_until_the_window_ends_by_the_servers_clock():
    # What the throttle sends: a reset time in ISO 8601 and no Retry-After.
    throttled = json_response(
        {"error": "Too many requests"},
        429,
        {
            "X-RateLimit-Limit": "300",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "2026-12-16T07:55:00.209023Z",
            "Date": "Wed, 16 Dec 2026 07:54:48 GMT",
        },
    )
    client, transport = offline(throttled, json_response({"id": "1"}))
    assert client.account("someone").collect() == [{"id": "1"}]
    assert sleeps(client) == [pytest.approx(12.209023)]
    assert len(transport.requests) == 2


def test_throttling_without_a_date_header_uses_the_local_clock():
    client, transport = offline()
    reset = datetime.fromtimestamp(client._time() + 30, UTC).isoformat()
    transport._queue.extend(
        [
            json_response({"error": "Too many requests"}, 429, {"X-RateLimit-Reset": reset}),
            json_response({"id": "1"}),
        ]
    )
    assert client.account("someone").collect() == [{"id": "1"}]
    assert sleeps(client) == [30.0]


def test_throttling_by_a_window_that_has_ended_backs_off():
    ended = {"X-RateLimit-Reset": "2026-12-16T07:55:00Z", "Date": "Wed, 16 Dec 2026 07:55:01 GMT"}
    throttled = json_response({"error": "Too many requests"}, 429, ended)
    client, _ = offline(throttled, throttled, json_response({"id": "1"}))
    assert client.account("someone").collect() == [{"id": "1"}]
    assert sleeps(client) == [1.0, 10.0]


def test_throttling_without_any_headers_backs_off():
    # Akkoma and Pleroma answer like this.
    client, _ = offline(json_response({"error": "Throttled"}, 429), json_response({"id": "1"}))
    assert client.account("someone").collect() == [{"id": "1"}]
    assert sleeps(client) == [5.0]


def test_a_wait_longer_than_max_wait_is_raised():
    headers = {
        "X-RateLimit-Reset": "2026-12-16T08:00:00.000000Z",
        "Date": "Wed, 16 Dec 2026 07:50:00 GMT",
    }
    client, _ = offline(json_response({"error": "Too many requests"}, 429, headers), max_wait=60)
    with pytest.raises(RateLimitError, match="Too many requests") as caught:
        client.account("someone").collect()
    assert caught.value.retry_after == 600.0


def test_an_empty_window_delays_the_next_request():
    headers = {
        "X-RateLimit-Limit": "300",
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": "2026-12-16T07:55:00.000000Z",
        "Date": "Wed, 16 Dec 2026 07:54:53 GMT",
    }
    client, _ = offline(json_response({"id": "1"}, headers=headers), json_response({"id": "2"}))
    client.account("one").collect()
    client.account("two").collect()
    assert sleeps(client) == [7.0]


def test_requests_are_a_second_apart_unless_told_otherwise():
    transport = MockTransport([json_response({"id": "1"}), json_response({"id": "2"})])
    client = Mastodon(HOME, transport=transport)
    clock = instant(client)
    client.account("one").collect()
    client.account("two").collect()
    assert clock.sleeps == [1.0]


def test_the_next_page_keeps_the_filters_the_link_leaves_out():
    # The tag timeline's links carry only limit, local and only_media.
    path = "/api/v1/timelines/tag/python"
    client, transport = offline(
        json_response(
            [{"id": "30"}, {"id": "20"}],
            headers=link(path, next="limit=5&max_id=20", prev="limit=5&min_id=30"),
        ),
        json_response([]),
    )
    statuses = client.hashtag("python", remote=True, any=["django", "#flask"], none="ai", limit=5)
    assert [status["id"] for status in statuses] == ["30", "20"]
    first_page, second_page = (request.params for request in transport.requests)
    assert first_page == {
        "remote": "true",
        "any[]": ["django", "flask"],
        "none[]": ["ai"],
        "limit": "5",
    }
    assert second_page == {**first_page, "max_id": "20"}


def test_a_timeline_ends_with_an_empty_page():
    path = "/api/v1/timelines/public"
    client, transport = offline(
        json_response([{"id": "2"}], headers=link(path, next="max_id=2", prev="min_id=2")),
        json_response([]),
    )
    assert [status["id"] for status in client.timeline()] == ["2"]
    assert len(transport.requests) == 2


def test_a_short_page_without_a_next_link_ends_the_list():
    path = "/api/v1/accounts/5/statuses"
    client, transport = offline(
        json_response([{"id": "9"}], headers=link(path, prev="limit=40&min_id=9&pinned=true"))
    )
    assert [status["id"] for status in client.account(id="5").statuses(pinned=True)] == ["9"]
    assert transport.requests[0].params == {"pinned": "true", "limit": "40"}
    assert len(transport.requests) == 1


def test_min_id_gives_the_one_page_after_it():
    # The link for older statuses would walk away from min_id. Keeping min_id
    # next to its max_id leaves nothing in between, which ends the list.
    path = "/api/v1/accounts/5/statuses"
    client, transport = offline(
        json_response(
            [{"id": "12"}, {"id": "11"}],
            headers=link(path, next="limit=40&max_id=11", prev="limit=40&min_id=12"),
        ),
        json_response([]),
    )
    statuses = client.account(id="5").statuses(params={"min_id": "10"})
    assert [status["id"] for status in statuses] == ["12", "11"]
    assert transport.requests[1].params == {"min_id": "10", "max_id": "11", "limit": "40"}


def test_follower_cursors_come_from_the_link_header():
    path = "/api/v1/accounts/5/followers"
    client, transport = offline(
        json_response(
            [{"id": "113984465025987504"}, {"id": "117772172117609449"}],
            headers=link(path, next="limit=2&max_id=126331845", prev="limit=2&since_id=126332200"),
        ),
        json_response([{"id": "3"}], headers=link(path, prev="limit=2&since_id=126331612")),
        page_size=2,
    )
    followers = client.account(id="5").followers()
    assert [account["id"] for account in followers] == [
        "113984465025987504",
        "117772172117609449",
        "3",
    ]
    assert [request.params for request in transport.requests] == [
        {"limit": "2"},
        {"limit": "2", "max_id": "126331845"},
    ]


def test_trends_page_by_the_offset_in_the_link():
    path = "/api/v1/trends/tags"
    client, transport = offline(
        json_response([{"name": "a"}, {"name": "b"}], headers=link(path, next="limit=2&offset=2")),
        json_response([{"name": "c"}]),
        page_size=2,
    )
    assert [tag["name"] for tag in client.trending_tags()] == ["a", "b", "c"]
    assert transport.requests[1].params == {"limit": "2", "offset": "2"}


def test_the_directory_pages_by_an_offset_the_client_counts():
    # A page can be shorter than asked and still not be the last: a server may
    # allow less than Mastodon does, and Mastodon's own search filters a page
    # after cutting it. Only an empty page ends the list.
    client, transport = offline(
        json_response([{"id": "1"}, {"id": "2"}]),
        json_response([{"id": "3"}]),
        json_response([{"id": "4"}]),
        json_response([]),
        page_size=2,
    )
    assert [account["id"] for account in client.directory(sort="new")] == ["1", "2", "3", "4"]
    assert [request.params for request in transport.requests] == [
        {"order": "new", "limit": "2"},
        {"order": "new", "limit": "2", "offset": "2"},
        {"order": "new", "limit": "2", "offset": "3"},
        {"order": "new", "limit": "2", "offset": "4"},
    ]


def test_what_the_directory_is_sorted_by_is_called_order_by_the_api():
    client, transport = offline(*[json_response([]) for _ in range(3)])
    client.directory().collect()
    client.directory(sort="new").collect()
    client.directory(params={"order": "new"}).collect()
    assert [request.params for request in transport.requests] == [
        {"order": "active", "limit": "80"},
        {"order": "new", "limit": "80"},
        {"order": "new", "limit": "80"},
    ]


def test_search_is_one_page_without_a_token_and_paged_with_one():
    def results(*ids: str):
        return json_response(
            {
                "accounts": [{"id": i} for i in ids],
                "statuses": [],
                "hashtags": [],
                "collections": [],
            }
        )

    client, transport = offline(results("1", "2"))
    assert [account["id"] for account in client.search_accounts("mastodon")] == ["1", "2"]
    assert len(transport.requests) == 1

    client, transport = offline(
        results("1", "2"), results("3"), results(), access_token="user-token"
    )
    found = client.search_accounts("mastodon", resolve=True)
    assert [account["id"] for account in found] == ["1", "2", "3"]
    assert [request.params for request in transport.requests] == [
        {"q": "mastodon", "type": "accounts", "resolve": "true", "limit": "40"},
        {"q": "mastodon", "type": "accounts", "resolve": "true", "limit": "40", "offset": "2"},
        {"q": "mastodon", "type": "accounts", "resolve": "true", "limit": "40", "offset": "3"},
    ]


SEARCHES = {
    "accounts": lambda client, limit: client.search_accounts("x", limit=limit),
    "statuses": lambda client, limit: client.search_statuses("x", limit=limit),
    "hashtags": lambda client, limit: client.search_hashtags("x", limit=limit),
}


def matches(kind: str, *ids: int, muted: tuple[int, ...] = ()):
    """An instance that finds ``ids``, and leaves out the muted ones after cutting a page."""

    def answer(request):
        start = int(request.params.get("offset", 0))
        cut = ids[start : start + int(request.params["limit"])]
        return json_response({kind: [{"id": n} for n in cut if n not in muted]})

    return answer


@pytest.mark.parametrize("kind", SEARCHES)
@pytest.mark.parametrize("token", [None, "user-token"])
def test_a_saved_search_continues_when_its_limit_is_raised(kind, token, tmp_path):
    def run(limit: int | None) -> list[int]:
        client, _ = answering(matches(kind, *range(9)), access_token=token)
        found = SEARCHES[kind](client, limit).resumable(tmp_path / "search.json")
        return [item["id"] for item in found]

    assert run(2) == [0, 1]
    assert run(5) == [2, 3, 4]


@pytest.mark.parametrize("kind", SEARCHES)
def test_a_page_size_does_not_cut_a_search_without_a_token_short(kind):
    client, transport = answering(matches(kind, *range(9)))
    client.page_size = 2
    assert len(SEARCHES[kind](client, None).collect()) == 9
    assert [request.params["limit"] for request in transport.requests] == ["40"]


def test_a_search_with_a_limit_looks_past_the_statuses_left_out():
    answer = matches("statuses", *range(9), muted=(0, 1))
    client, _ = answering(answer, access_token="user-token")
    assert client.search_statuses("x", limit=1).collect() == [{"id": 2}]


def test_status_search_moves_on_by_the_page_it_asked_for():
    # Mastodon cuts a page of statuses to the limit, then leaves out those of
    # accounts the user mutes. Moving on by what came back would ask for some
    # of the same statuses again.
    statuses = [{"id": str(n), "muted": n % 7 == 0} for n in range(100)]

    def answer(request):
        start = int(request.params.get("offset", 0))
        cut = statuses[start : start + int(request.params["limit"])]
        shown = [status for status in cut if not status["muted"]]
        return json_response({"accounts": [], "statuses": shown, "hashtags": []})

    client, transport = answering(answer, access_token="user-token")
    found = [status["id"] for status in client.search_statuses("x")]
    assert found == [status["id"] for status in statuses if not status["muted"]]
    offsets = [request.params.get("offset") for request in transport.requests]
    assert offsets == [None, "40", "80", "120"]


def test_page_sizes_follow_the_limit_and_the_endpoint():
    def answer(request):
        return json_response({"id": "1"} if request.url.endswith("/statuses/1") else [])

    def sizes(build, page_size: int | None = None) -> str:
        client, transport = answering(answer)
        client.page_size = page_size
        build(client).collect()
        return transport.requests[-1].params["limit"]

    assert sizes(lambda c: c.account(id="1").statuses()) == "40"
    assert sizes(lambda c: c.account(id="1").statuses(limit=5)) == "5"
    assert sizes(lambda c: c.account(id="1").statuses(limit=500)) == "40"
    assert sizes(lambda c: c.account(id="1").followers()) == "80"
    assert sizes(lambda c: c.status("1").favourited_by(limit=200)) == "80"
    assert sizes(lambda c: c.trending_tags()) == "20"
    assert sizes(lambda c: c.trending_links(limit=30)) == "20"
    assert sizes(lambda c: c.trending_statuses()) == "40"
    assert sizes(lambda c: c.directory()) == "80"
    assert sizes(lambda c: c.hashtag("python"), page_size=10) == "10"
    assert sizes(lambda c: c.hashtag("python", limit=3), page_size=10) == "3"


def test_local_and_remote_together_are_refused():
    # Mastodon ignores each of the two when it is given both.
    client, transport = offline(json_response([]))
    for build in (
        lambda: client.timeline(local=True, remote=True),
        lambda: client.hashtag("python", local=True, remote=True),
        lambda: client.search_hashtags("x").statuses(local=True, remote=True),
    ):
        with pytest.raises(ConfigurationError, match="local and remote"):
            build()
    client.timeline(remote=True).collect()
    assert [request.params for request in transport.requests] == [{"remote": "true", "limit": "40"}]


def test_extra_parameters_go_to_the_api_and_win():
    client, transport = offline(json_response([]), json_response([]))
    client.account(id="1").statuses(tagged="#Python", params={"since_id": "100"}).collect()
    assert transport.requests[0].params == {"tagged": "Python", "since_id": "100", "limit": "40"}
    client.hashtag("python", any="django", params={"any[]": "flask", "max_id": "200"}).collect()
    assert transport.requests[1].params == {"any[]": "flask", "max_id": "200", "limit": "40"}


def test_a_boost_leads_to_the_status_it_boosts():
    boost = {"id": "50", "reblog": {"id": "7", "reblog": None}}
    client, transport = offline(
        json_response([boost, {"id": "40", "reblog": None}]),
        json_response([{"id": "a"}]),
        json_response([{"id": "b"}]),
    )
    fans = client.account(id="1").statuses().favourited_by().with_parent("status")
    assert fans.collect() == [{"id": "a", "status": "7"}, {"id": "b", "status": "40"}]
    assert [request.url for request in transport.requests[1:]] == [
        f"{HOME}/api/v1/statuses/7/favourited_by",
        f"{HOME}/api/v1/statuses/40/favourited_by",
    ]


def test_the_edges_of_a_boost_given_by_id_follow_the_status_it_boosts():
    def answer(request):
        path = request.url.removeprefix(f"{HOME}/api/v1/")
        if path == "statuses/B":
            return json_response({"id": "B", "reblog": {"id": "A"}})
        if path == "statuses/A/context":
            reply = {"id": "r1", "in_reply_to_id": "A"}
            return json_response({"ancestors": [], "descendants": [reply]})
        return json_response({"ancestors": [], "descendants": []})

    client, transport = answering(answer)
    assert [s["id"] for s in client.status("B").replies()] == ["r1"]
    assert [s["id"] for s in client.status("B").limit(1).replies()] == ["r1"]
    assert [s["id"] for s in client.status("B").conversation()] == ["r1"]
    assert {request.url for request in transport.requests} == {
        f"{HOME}/api/v1/statuses/B",
        f"{HOME}/api/v1/statuses/A/context",
    }


def test_conversation_and_ancestors_are_the_two_halves_of_the_context():
    context = {
        "ancestors": [{"id": "1", "in_reply_to_id": None}, {"id": "2", "in_reply_to_id": "1"}],
        "descendants": [
            {"id": "4", "in_reply_to_id": "3"},
            {"id": "5", "in_reply_to_id": "4"},
            {"id": "6", "in_reply_to_id": "3"},
        ],
    }
    client, transport = answering(
        lambda request: json_response(
            {"id": "3"} if request.url.endswith("/statuses/3") else context
        )
    )
    status = client.status("3")
    assert [s["id"] for s in status.conversation()] == ["4", "5", "6"]
    assert [s["id"] for s in status.conversation(limit=2)] == ["4", "5"]
    assert [s["id"] for s in status.replies()] == ["4", "6"]
    assert [s["id"] for s in status.replies(limit=2)] == ["4", "6"]
    assert [s["id"] for s in status.ancestors()] == ["1", "2"]
    assert {request.url for request in transport.requests} == {
        f"{HOME}/api/v1/statuses/3",
        f"{HOME}/api/v1/statuses/3/context",
    }
    assert all(request.params == {} for request in transport.requests)


def test_a_link_that_stopped_trending_is_passed_over():
    client, transport = offline(
        json_response([{"url": "https://a.example/1"}, {"url": "https://b.example/2"}]),
        json_response({"error": "Record not found"}, 404),
        json_response([{"id": "9"}]),
    )
    assert client.trending_links().statuses(limit=1).collect() == [{"id": "9"}]
    assert transport.requests[2].params == {"url": "https://b.example/2", "limit": "1"}


def test_hashtags_in_paths_are_escaped():
    client, transport = offline(json_response([]))
    client.hashtag("#Qualitätskatzen").collect()
    assert transport.requests[0].url == f"{HOME}/api/v1/timelines/tag/Qualit%C3%A4tskatzen"


def test_paginate_copes_with_single_objects_and_offset_lists():
    client, transport = offline(
        json_response({"domain": "example.social"}),
        json_response([{"id": "1"}]),
        json_response([]),
    )
    assert client.paginate("api/v2/instance").collect() == [{"domain": "example.social"}]
    assert client.paginate("api/v1/directory").collect() == [{"id": "1"}]
    assert transport.requests[2].params == {"offset": "1"}


def test_since_counts_a_boost_by_when_it_was_made(collect):
    old, new = "2020-01-01T00:00:00.000Z", "2026-12-28T00:00:00.000Z"
    statuses = [
        {"id": "3", "created_at": new, "reblog": {"id": "1", "created_at": old}},
        {"id": "2", "created_at": old, "reblog": {"id": "9", "created_at": new}},
    ]
    client, _ = offline(json_response(statuses))
    found = collect(client.account(id="7").statuses(since="2026-12-28"))
    assert [status["id"] for status in found] == ["3"]


@pytest.mark.parametrize(("limit", "wanted"), [(None, ["4", "2"]), (2, ["4", "2"]), (1, ["4"])])
def test_a_status_that_came_late_does_not_end_the_list_at_since(collect, limit, wanted):
    dates = {
        "4": "2026-12-28T02:00:00.000Z",
        # An hour late, so it is before one that was posted after it.
        "3": "2026-12-27T23:30:00.000Z",
        "2": "2026-12-28T00:10:00.000Z",
        "1": "2026-12-26T09:00:00.000Z",
    }
    statuses = [{"id": id, "created_at": at} for id, at in dates.items()]
    client, _ = offline(json_response(statuses))
    found = collect(client.account(id="7").statuses(since="2026-12-28", limit=limit))
    assert [status["id"] for status in found] == wanted


def test_nothing_is_requested_after_a_status_more_than_a_day_older_than_since(collect):
    path = "/api/v1/accounts/7/statuses"
    client, transport = offline(
        json_response(
            [
                {"id": "5", "created_at": "2026-12-28T00:00:00.000Z"},
                {"id": "4", "created_at": "2026-12-27T00:00:01.000Z"},
            ],
            headers=link(path, next="max_id=4"),
        ),
        json_response(
            [
                {"id": "3", "created_at": "2026-12-27T00:00:00.000Z"},
                {"id": "2", "created_at": "2026-12-26T23:59:59.000Z"},
                {"id": "1", "created_at": "2026-12-28T00:00:00.000Z"},
            ],
            headers=link(path, next="max_id=1"),
        ),
    )
    found = collect(client.account(id="7").statuses(since="2026-12-28"))
    assert [status["id"] for status in found] == ["5"]
    assert len(transport.requests) == 2


@pytest.mark.parametrize("options", [{"pinned": True}, {"params": {"pinned": True}}])
def test_since_is_refused_for_pinned_statuses(options):
    client, transport = offline(json_response([{"id": "1", "created_at": "2020-01-01T00:00:00Z"}]))
    with pytest.raises(ConfigurationError, match="since cannot be combined with pinned"):
        client.account(id="7").statuses(**options, since="2026-12-28")
    assert transport.requests == []
    assert len(client.account(id="7").statuses(**options).collect()) == 1


def test_query_types():
    client = Mastodon(HOME)
    assert isinstance(client.account("a"), Accounts)
    assert isinstance(client.account("a").statuses(), Statuses)
    assert isinstance(client.account("a").followers(), Accounts)
    assert isinstance(client.account("a").following(), Accounts)
    assert isinstance(client.status("1"), Statuses)
    assert isinstance(client.status("1").replies(), Statuses)
    assert isinstance(client.status("1").conversation(), Statuses)
    assert isinstance(client.status("1").ancestors(), Statuses)
    assert isinstance(client.status("1").reblogged_by(), Accounts)
    assert isinstance(client.status("1").favourited_by(), Accounts)
    assert isinstance(client.hashtag("a"), Statuses)
    assert isinstance(client.timeline(), Statuses)
    assert isinstance(client.search_accounts("a"), Accounts)
    assert isinstance(client.search_statuses("a"), Statuses)
    assert isinstance(client.search_hashtags("a"), Tags)
    assert isinstance(client.search_hashtags("a").statuses(), Statuses)
    assert isinstance(client.trending_tags(), Tags)
    assert isinstance(client.trending_statuses(), Statuses)
    assert isinstance(client.trending_links(), Links)
    assert isinstance(client.trending_links().statuses(), Statuses)
    assert isinstance(client.directory(), Accounts)


@pytest.mark.parametrize(
    "url",
    [
        "api/v1/streaming/public",
        "/api/v1/streaming/hashtag?tag=chess",
        f"{HOME}/api/v1/streaming/public/local",
        "https://streaming.example.social/api/v1/streaming/user/",
        "api/v1/streaming",
    ],
)
def test_the_streaming_api_is_refused(fetch, collect, url):
    client, transport = offline()
    for ask in (lambda: fetch(client, url), lambda: collect(client.paginate(url, limit=1))):
        with pytest.raises(ConfigurationError, match=r"streaming\S* is in the streaming API"):
            ask()
    assert transport.requests == []


def test_a_hashtag_called_streaming_is_asked_for(collect):
    client, transport = offline(json_response([{"id": "1"}]))
    assert collect(client.hashtag("streaming")) == [{"id": "1"}]
    assert [r.url for r in transport.requests] == [f"{HOME}/api/v1/timelines/tag/streaming"]
