"""X.

The first half replays recordings of the real API. Recording costs money, a
few cents for the whole file, because X bills every post and user it returns:
``pytest tests/test_x.py --record -k "not archive"`` makes them again and
leaves out the full-archive search, whose cassette is written by hand.
``ANONYMISE`` replaces the people other than @XDevelopers before a recording
is saved, including the text of theirs that @XDevelopers reposts and the
posts it replies to or quotes. The second half uses hand-written responses
for errors, throttling and paging that cannot be recorded on demand.
"""

from __future__ import annotations

import asyncio
import io
from datetime import date

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    Request,
)
from socialreaper.cli import main
from socialreaper.platforms.x import (
    DEFAULT_POST_FIELDS,
    DEFAULT_USER_FIELDS,
    Posts,
    Users,
    X,
)
from socialreaper.testing import MockTransport, instant, json_response

from .anonymiser import Anonymiser, Rule

XDEVELOPERS = "2244994945"
#: The post pinned to @XDevelopers' profile in December 2026.
PINNED = "2019881223666233717"
MISSING_USER = "zq_sr2_nope_91x"
MISSING_POST = "2019881223666233718"
#: Posts that @XDevelopers wrote, without the ones it reposted or replied with.
ORIGINALS = ["reposts", "replies"]

#: As much of https://api.x.com/2/openapi.json as ``call()`` is tested with.
SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "X API v2", "version": "2.175"},
    "servers": [{"url": "https://api.x.com"}],
    "paths": {
        "/2/users/{id}/tweets": {
            "get": {
                "operationId": "getUsersPosts",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "max_results", "in": "query", "schema": {"type": "integer"}},
                    {"name": "pagination_token", "in": "query", "schema": {"type": "string"}},
                    {
                        "name": "post.fields",
                        "in": "query",
                        "explode": False,
                        "style": "form",
                        "schema": {"type": "array", "items": {"type": "string"}},
                    },
                ],
            }
        },
        "/2/users/{id}": {
            "get": {
                "operationId": "getUsersById",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                ],
            }
        },
        "/2/tweets/search/stream": {
            "get": {
                "operationId": "streamPosts",
                "parameters": [
                    {"name": "backfill_minutes", "in": "query", "schema": {"type": "integer"}},
                ],
            }
        },
        "/2/tweets/firehose/stream": {
            "get": {
                "operationId": "streamPostsFirehose",
                "parameters": [
                    {
                        "name": "partition",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "integer"},
                    },
                ],
            }
        },
    },
}


def _ours(item) -> bool:
    return "text" in item and item.get("author_id") == XDEVELOPERS


def _answers_someone(item) -> bool:
    """A reply of @XDevelopers to someone else, whose post starts the conversation."""
    return _ours(item) and item.get("in_reply_to_user_id") not in (None, XDEVELOPERS)


def _shares_someone(item) -> bool:
    """A repost or quote of @XDevelopers, whose text is someone else's words or names them."""
    kinds = {ref.get("type") for ref in item.get("referenced_tweets", [])}
    return _ours(item) and (item["text"].startswith("RT @") or "quoted" in kinds)


ANONYMISE = Anonymiser(
    # A user.
    Rule(
        lambda item: "username" in item and "name" in item,
        ids=["id"],
        handles=["username"],
        names=["name"],
        text=["description", "location"],
        urls=["profile_image_url", "url"],
        clear=["entities", "pinned_tweet_id", "most_recent_tweet_id"],
    ),
    # A user named in a post.
    Rule(
        lambda item: "username" in item and "start" in item,
        ids=["id"],
        handles=["username"],
    ),
    # Posts of @XDevelopers are kept, but not what they say of others.
    Rule(
        _answers_someone,
        ids=["referenced_tweets.id", "conversation_id", "in_reply_to_user_id"],
        text=["text", "note_tweet.text"],
        clear=["entities.urls", "entities.annotations", "note_tweet.entities"],
    ),
    Rule(
        _shares_someone,
        ids=["referenced_tweets.id"],
        text=["text", "note_tweet.text"],
        clear=["entities.urls", "entities.annotations", "note_tweet.entities"],
    ),
    # A post. Without author_id it is replaced unless the test asked for it.
    Rule(
        lambda item: "text" in item and "id" in item,
        ids=["id", "author_id", "edit_history_tweet_ids", "edit_history_post_ids"],
        text=["text", "note_tweet.text"],
        clear=["entities.urls", "entities.annotations", "note_tweet.entities"],
    ),
    keep=[XDEVELOPERS],
)


@pytest.fixture
def x(make_client) -> X:
    return make_client(
        X, bearer_token="test-bearer-token", fixed={"spec": SPEC}, anonymise=ANONYMISE
    )


def recorded(client: X) -> list[dict]:
    """The requests in the cassette a test is recording or replaying."""
    return [interaction["request"] for interaction in client._transport.cassette.interactions]


def test_user(x, first):
    user = first(x.user("@XDevelopers"))
    assert user["id"] == XDEVELOPERS
    assert user["username"] == "XDevelopers"
    assert {"created_at", "description", "verified", "protected"} <= user.keys()
    assert {"followers_count", "tweet_count"} <= user["public_metrics"].keys()
    assert first(x.user(id=XDEVELOPERS))["username"] == "XDevelopers"


def test_users(x, collect):
    users = collect(x.users(["XDevelopers", MISSING_USER], ids=[XDEVELOPERS]))
    assert [user["id"] for user in users] == [XDEVELOPERS, XDEVELOPERS]


def test_missing_user(x, first):
    with pytest.raises(NotFoundError, match="Could not find user") as caught:
        first(x.user(MISSING_USER))
    assert caught.value.status == 200
    assert caught.value.code == "resource-not-found"
    # Batch lookups leave unknown users out.
    assert first(x.users([MISSING_USER])) is None


def test_user_posts_follow_pages(x, collect):
    posts = collect(x.user(id=XDEVELOPERS).posts(limit=8, params={"max_results": 5}))
    assert len(posts) == 8
    assert len({post["id"] for post in posts}) == 8
    assert all(post["author_id"] == XDEVELOPERS for post in posts)
    expected = {"created_at", "text", "lang", "conversation_id", "edit_history_tweet_ids"}
    assert expected <= posts[0].keys()
    assert {"retweet_count", "like_count", "reply_count"} <= posts[0]["public_metrics"].keys()
    # With an id there is no user lookup: both requests are for the timeline.
    first_page, second_page = recorded(x)
    assert first_page["url"] == second_page["url"]
    assert first_page["url"].endswith(f"/users/{XDEVELOPERS}/tweets")
    assert "pagination_token" not in first_page["params"]
    assert "pagination_token" in second_page["params"]


def test_user_posts_without_reposts_and_replies(x, collect):
    posts = collect(x.user(id=XDEVELOPERS).posts(limit=5, exclude=ORIGINALS))
    # X leaves these out after it has chosen the page, so a page can be short.
    assert 0 < len(posts) <= 5
    kinds = {ref["type"] for post in posts for ref in post.get("referenced_tweets", [])}
    assert kinds <= {"quoted"}
    assert recorded(x)[0]["params"]["exclude"] == "retweets,replies"


def test_a_username_chains_to_posts(x, collect):
    posts = collect(x.user("XDevelopers").posts(limit=3).with_parent("user_id"))
    assert len(posts) == 3
    assert all(post["user_id"] == post["author_id"] == XDEVELOPERS for post in posts)
    lookup, timeline = recorded(x)
    assert lookup["url"].endswith("/users/by/username/XDevelopers")
    # Five is the smallest page X sells.
    assert timeline["params"]["max_results"] == "5"


def test_search_recent(x, collect):
    posts = collect(
        x.search("from:XDevelopers", limit=10, expansions="author_id", user_fields="username")
    )
    assert len(posts) <= 10
    assert all(post["author_id"] == XDEVELOPERS for post in posts)
    assert all(post["includes"]["users"][0]["username"] == "XDevelopers" for post in posts)
    (request,) = recorded(x)[:1]
    assert request["url"] == "https://api.x.com/2/tweets/search/recent"
    assert request["params"]["max_results"] == "10"


def test_search_archive(x, collect):
    posts = collect(
        x.search(
            "from:XDevelopers -is:retweet -is:reply",
            archive=True,
            limit=10,
            since="2026-02-06",
            until=date(2026, 2, 7),
        )
    )
    assert [post["id"] for post in posts] == [PINNED]
    assert posts[0]["author_id"] == XDEVELOPERS
    (request,) = recorded(x)
    assert request["url"] == "https://api.x.com/2/tweets/search/all"
    assert request["params"]["start_time"] == "2026-02-06T00:00:00Z"


def test_post_and_posts(x, first, collect):
    post = first(x.post(PINNED))
    assert post["id"] == PINNED
    assert post["author_id"] == XDEVELOPERS
    assert {"created_at", "text", "public_metrics", "edit_history_tweet_ids"} <= post.keys()
    # Batch lookups leave unknown posts out; a single lookup says so.
    assert [found["id"] for found in collect(x.posts([PINNED, MISSING_POST]))] == [PINNED]
    with pytest.raises(NotFoundError):
        first(x.post(MISSING_POST))


def test_generic_calls(x, fetch, collect):
    body = fetch(x, "users/by/username/XDevelopers")
    assert body["data"]["id"] == XDEVELOPERS
    posts = collect(x.paginate(f"users/{XDEVELOPERS}/tweets", params={"max_results": 5}, limit=6))
    assert len(posts) == 6
    assert "edit_history_tweet_ids" in posts[0]
    # call() speaks the OpenAPI description's names, and X answers in kind.
    called = collect(
        x.call(
            "getUsersPosts",
            id=XDEVELOPERS,
            max_results=5,
            post_fields=["created_at", "public_metrics"],
            limit=6,
        )
    )
    assert [post["id"] for post in called] == [post["id"] for post in posts]
    assert "edit_history_post_ids" in called[0]
    assert "repost_count" in called[0]["public_metrics"]


def test_resume_part_way_through(x):
    query = x.user(id=XDEVELOPERS).posts(limit=8, params={"max_results": 5})
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(6)]
    rest = [post["id"] for post in query.resume(iterator.checkpoint)]
    assert len(rest) == 2
    assert len(set(taken + rest)) == 8


# -- hand-written responses ----------------------------------------------------

# Copied from the API on 2026-12-16.
UNAUTHORIZED = {
    "title": "Unauthorized",
    "type": "about:blank",
    "status": 401,
    "detail": "Unauthorized",
}
NO_SUCH_USER = {
    "errors": [
        {
            "detail": "Could not find user with username: [zq_sr2_nope_91x].",
            "parameter": "username",
            "resource_id": "zq_sr2_nope_91x",
            "resource_type": "user",
            "title": "Not Found Error",
            "type": "https://api.x.com/2/problems/resource-not-found",
            "value": "zq_sr2_nope_91x",
        }
    ]
}
BAD_PARAMETER = {
    "detail": "One or more parameters to your request was invalid.",
    "errors": [
        {
            "message": "The `max_results` query parameter value [1] is not between 10 and 100",
            "parameters": {"max_results": ["1"]},
        },
        {
            "message": "The query parameter [bogus] is not one of [query,max_results,next_token,"
            "pagination_token,start_time,end_time,since_id,until_id,sort_order,expansions,"
            "post.fields,media.fields,poll.fields,place.fields,user.fields]",
            "parameters": {"bogus": ["1"]},
        },
    ],
    "title": "Invalid Request",
    "type": "https://api.x.com/2/problems/invalid-request",
}
APP_ONLY_REFUSED = {
    "title": "Unsupported Authentication",
    "detail": "Authenticating with OAuth 2.0 Application-Only is forbidden for this endpoint.  "
    "Supported authentication types are [OAuth 1.0a User Context, OAuth 2.0 User Context].",
    "type": "https://api.twitter.com/2/problems/unsupported-authentication",
    "status": 403,
}
# Copied from X's documentation: none of these could be provoked on demand.
THROTTLED = {
    "type": "about:blank",
    "title": "Too Many Requests",
    "detail": "Rate limit exceeded: the per-app limit of 450 requests per 15 minutes for this "
    "endpoint has been reached (0 requests remaining). Resets at 2026-12-02T01:15:00Z "
    "(in 42 seconds).",
    "status": 429,
    "limit_scope": "app",
    "limit_window": "15m",
    "limit": 450,
    "remaining": 0,
    "reset": 1796174100,
    "retry_after": 42,
}
THROTTLED_OLD_STYLE = {"errors": [{"code": 88, "message": "Rate limit exceeded"}]}
CREDITS_DEPLETED = {
    "type": "https://api.x.com/2/problems/credits-depleted",
    "title": "CreditsDepleted",
    "detail": "Your account has no credits left.",
    "billing_url": "https://console.x.com",
    "status": 402,
}
USAGE_CAPPED = {
    "type": "https://api.x.com/2/problems/usage-capped",
    "title": "UsageCapExceeded",
    "detail": "Usage cap exceeded: Monthly product cap",
    "used": 3000000,
    "cap": 3000000,
    "status": 429,
}


def offline(*responses, **options) -> tuple[X, MockTransport]:
    transport = MockTransport(list(responses))
    client = X("the-bearer-token", transport=transport, **options)
    instant(client)
    return client, transport


def page(*ids: str, next_token: str | None = None, **extra) -> dict:
    meta: dict = {"result_count": len(ids)}
    if next_token:
        meta["next_token"] = next_token
    body: dict = {"meta": meta, **extra}
    if ids:
        body["data"] = [{"id": id} for id in ids]
    return body


def test_requests_carry_the_bearer_token():
    client, transport = offline(json_response({"data": {"id": "1", "username": "someone"}}))
    assert client.user("@someone").collect() == [{"id": "1", "username": "someone"}]
    (request,) = transport.requests
    assert request.url == "https://api.x.com/2/users/by/username/someone"
    assert request.params == {"user.fields": ",".join(DEFAULT_USER_FIELDS)}
    assert request.headers["Authorization"] == "Bearer the-bearer-token"
    assert "Cookie" not in request.headers


def test_arguments_are_checked_before_any_request():
    with pytest.raises(ConfigurationError):
        X("")
    with pytest.raises(ConfigurationError):
        X("token").user()
    with pytest.raises(ConfigurationError):
        X("token").user("someone", id=1)


def test_limit_has_no_default_where_every_item_is_billed():
    client = X("token")
    with pytest.raises(TypeError, match="limit"):
        client.search("python")
    with pytest.raises(TypeError, match="limit"):
        client.user(id=1).posts()
    with pytest.raises(ConfigurationError, match="limit must be a whole number"):
        client.search("python", limit="all")


def test_bad_credentials():
    client, transport = offline(json_response(UNAUTHORIZED, 401))
    with pytest.raises(AuthenticationError, match="Unauthorized") as caught:
        client.user("someone").collect()
    assert caught.value.status == 401
    assert "the-bearer-token" not in str(caught.value)
    assert len(transport.requests) == 1


def test_a_missing_user_is_not_found_although_x_answers_200():
    client, _ = offline(json_response(NO_SUCH_USER), json_response(NO_SUCH_USER))
    with pytest.raises(NotFoundError, match=r"Could not find user with username") as caught:
        client.fetch("users/by/username/zq_sr2_nope_91x")
    assert caught.value.code == "resource-not-found"
    # The same answer to a batch lookup means that none of them exist.
    assert client.users(["zq_sr2_nope_91x"]).collect() == []


def test_something_that_may_not_be_seen_is_forbidden():
    hidden = {
        "errors": [
            {
                "detail": "Sorry, you are not authorized to see the user with id: [5].",
                "title": "Authorization Error",
                "resource_type": "user",
                "type": "https://api.twitter.com/2/problems/not-authorized-for-resource",
            }
        ]
    }
    client, _ = offline(json_response(hidden))
    with pytest.raises(ForbiddenError, match="not authorized"):
        client.user(id=5).posts(limit=5).collect()


def test_a_batch_lookup_keeps_what_it_found():
    found = {"data": [{"id": "1"}], "errors": NO_SUCH_USER["errors"]}
    client, _ = offline(json_response(found))
    assert client.posts(["1", "2"]).collect() == [{"id": "1"}]


def test_a_bad_parameter():
    client, _ = offline(json_response(BAD_PARAMETER, 400))
    with pytest.raises(BadRequestError, match="not between 10 and 100") as caught:
        client.search("from:XDevelopers", limit=1, params={"max_results": 1, "bogus": 1}).collect()
    assert caught.value.code == "invalid-request"
    assert "[bogus] is not one of" in caught.value.message


def test_an_endpoint_that_needs_a_user_token_is_forbidden():
    client, transport = offline(json_response(APP_ONLY_REFUSED, 403))
    with pytest.raises(ForbiddenError, match="Application-Only is forbidden") as caught:
        client.fetch("users/me")
    assert caught.value.code == "unsupported-authentication"
    assert len(transport.requests) == 1


def test_throttling_waits_for_retry_after():
    client, transport = offline(
        json_response(THROTTLED, 429, {"retry-after": "42"}), json_response(page("1"))
    )
    assert client.search("python", limit=10).collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps == [42.0]
    assert len(transport.requests) == 2


def test_throttling_without_retry_after_waits_for_the_window():
    client, transport = offline()
    headers = {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(client._time() + 30)}
    transport._queue.extend(
        [json_response(THROTTLED_OLD_STYLE, 429, headers), json_response(page("1"))]
    )
    assert client.search("python", limit=10).collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps == [30.0]


@pytest.mark.parametrize(
    "headers",
    [{"retry-after": "0"}, {"x-rate-limit-remaining": "0", "x-rate-limit-reset": "900000"}],
)
def test_throttling_that_says_to_go_on_at_once_backs_off(headers):
    throttled = json_response(THROTTLED_OLD_STYLE, 429, headers)
    client, _ = offline(throttled, throttled, json_response(page("1")))
    assert client.search("python", limit=10).collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps == [1.0, 10.0]


def test_a_daily_limit_is_waited_for_until_it_resets():
    client, transport = offline(max_wait=None)
    now = client._time()
    window = {"x-rate-limit-remaining": "100", "x-rate-limit-reset": str(now + 600)}
    daily = {**THROTTLED, "limit_window": "24h", "reset": now + 50_000}
    del daily["retry_after"]
    transport._queue.extend([json_response(daily, 429, window), json_response(page("1"))])
    assert client.search("python", limit=10).collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps == [50_000.0]
    # The same said only by the 24-hour headers.
    client, transport = offline()
    headers = {
        **window,
        "x-app-limit-24hour-remaining": "0",
        "x-app-limit-24hour-reset": str(client._time() + 50_000),
    }
    transport._queue.append(json_response(THROTTLED_OLD_STYLE, 429, headers))
    with pytest.raises(RateLimitError) as caught:
        client.search("python", limit=10).collect()
    assert caught.value.retry_after == 50_000
    assert len(transport.requests) == 1


def test_a_wait_longer_than_max_wait_is_raised():
    client, _ = offline(json_response(THROTTLED, 429, {"retry-after": "600"}), max_wait=60)
    with pytest.raises(RateLimitError, match="Rate limit exceeded") as caught:
        client.search("python", limit=10).collect()
    assert not isinstance(caught.value, QuotaExceededError)
    assert caught.value.retry_after == 600


def test_an_empty_window_delays_only_its_own_endpoint():
    client, transport = offline()
    spent = {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(client._time() + 20)}
    transport._queue.extend(
        [
            json_response(page("1"), headers=spent),
            json_response({"data": {"id": "9"}}),
            json_response(page("2")),
        ]
    )
    client.user(id=5).posts(limit=5).collect()
    client.user("someone").collect()
    assert client._sleep.__self__.sleeps == []
    client.user(id=6).posts(limit=5).collect()
    assert client._sleep.__self__.sleeps == [20.0]


def test_rate_limits_are_kept_per_endpoint():
    client = X("token")
    assert client._bucket(Request.get("users/5/tweets")) == "users/:id/tweets"
    assert client._bucket(Request.get("users/by/username/someone")) == "users/by/username/:id"
    assert client._bucket(Request.get("https://api.x.com/2/tweets/search/all")) == (
        "tweets/search/all"
    )
    # A gateway can put its own path before the version, or leave the version to the request.
    for base, version in (
        ("https://gateway.example/x/2", ""),
        ("https://gateway.example/2", ""),
        ("https://gateway.example", "/2"),
        ("https://api.x.com", "/2"),
    ):
        client = X("token", base_url=base)
        full = Request.get(f"{base}{version}/tweets/search/all")
        assert client._bucket(full) == "tweets/search/all"
        assert client._bucket(Request.get("users/5/tweets")) == "users/:id/tweets"


@pytest.mark.parametrize(
    ("base", "url"),
    [
        ("https://gateway.example/x/2", "https://gateway.example/x/2/tweets/search/all"),
        ("https://gateway.example", "https://gateway.example/2/tweets/search/all"),
    ],
)
def test_archive_search_by_full_url_is_spaced_under_another_base(base, url):
    client, transport = offline(*[json_response(page(str(n))) for n in range(3)], base_url=base)
    for _ in range(3):
        client.paginate(url, params={"query": "python"}, limit=None).collect()
    assert [r.url for r in transport.requests] == [url] * 3
    assert client._sleep.__self__.sleeps == [1.0, 1.0]


@pytest.mark.parametrize("body", [CREDITS_DEPLETED, USAGE_CAPPED])
def test_running_out_of_credit_or_quota_is_not_retried(body):
    client, transport = offline(json_response(body, body["status"], {"retry-after": "5"}))
    with pytest.raises(QuotaExceededError) as caught:
        client.search("python", limit=10).collect()
    assert caught.value.code == body["type"].rsplit("/", 1)[1]
    assert len(transport.requests) == 1
    assert client._sleep.__self__.sleeps == []


def test_an_empty_page_with_a_token_is_not_the_end():
    client, transport = offline(
        json_response(page("1", "2", next_token="t1")),
        json_response(page(next_token="t2")),
        json_response(page("3")),
    )
    assert [post["id"] for post in client.search("python", limit=None)] == ["1", "2", "3"]
    assert "pagination_token" not in transport.requests[0].params
    assert [r.params["pagination_token"] for r in transport.requests[1:]] == ["t1", "t2"]
    assert all("next_token" not in r.params for r in transport.requests)


def test_user_search_takes_its_cursor_as_next_token():
    client, transport = offline(json_response(page("1", next_token="t1")), json_response(page("2")))
    found = client.paginate("users/search", params={"query": "developers"}, limit=None).collect()
    assert [user["id"] for user in found] == ["1", "2"]
    assert transport.requests[1].params == {"query": "developers", "next_token": "t1"}


def test_a_cursor_given_as_next_token_stays_next_token():
    client, transport = offline(json_response(page("1", next_token="t1")), json_response(page("2")))
    start = {"query": "python", "next_token": "t0"}
    client.paginate("tweets/search/recent", params=start, limit=None).collect()
    assert transport.requests[1].params == {"query": "python", "next_token": "t1"}


@pytest.mark.parametrize(
    ("limit", "minimum", "maximum", "size"),
    [
        (None, 10, 100, 100),
        (0, 5, 100, 5),
        (3, 5, 100, 5),
        (10, 10, 100, 10),
        (100, 10, 100, 100),
        (101, 10, 100, 51),
        (250, 10, 100, 84),
        (250, 10, 500, 250),
        (1200, 10, 500, 400),
    ],
)
def test_pages_are_no_bigger_than_the_limit_needs(limit, minimum, maximum, size):
    client, _ = offline()
    assert client._max_results(limit, minimum, maximum) == size


@pytest.mark.parametrize(
    ("limit", "size"),
    [(None, 20), (250, 20), (30, 15), (3, 10)],
)
def test_the_client_page_size_caps_pages_but_not_below_the_minimum(limit, size):
    client, _ = offline(page_size=20)
    assert client._max_results(limit, 10, 100) == size
    client.page_size = 4
    assert client._max_results(limit, 10, 100) == 10


def test_the_page_size_follows_the_limit():
    client, transport = offline(
        json_response(page("1")), json_response(page("2")), json_response(page("3"))
    )
    client.search("python", limit=250).collect()
    client.user(id=5).posts(limit=3).collect()
    client.search("python", limit=250, params={"max_results": 20}).collect()
    assert [r.params["max_results"] for r in transport.requests] == ["84", "5", "20"]


def test_the_page_size_follows_the_client():
    client, transport = offline(*[json_response(page("1")) for _ in range(3)], page_size=50)
    client.search("python", limit=None).collect()
    client.search("python", limit=250).collect()
    client.user(id=5).posts(limit=30).collect()
    assert [r.params["max_results"] for r in transport.requests] == ["50", "50", "30"]


def serve_short_pages(short_by: int, pages: int = 10) -> tuple[X, MockTransport, list[int]]:
    """A client whose every page holds ``short_by`` posts fewer than it asked for."""
    sizes: list[int] = []

    def handle(request):
        asked = int(request.params["max_results"])
        sizes.append(asked)
        start = request.params.get("pagination_token", "t0")
        ids = [f"{start}-{n}" for n in range(max(0, asked - short_by))]
        return json_response(
            page(*ids, next_token=f"t{len(sizes)}" if len(sizes) < pages else None)
        )

    transport = MockTransport(handle)
    client = X("the-bearer-token", transport=transport)
    instant(client)
    return client, transport, sizes


def test_a_short_page_is_followed_by_a_page_of_what_is_left():
    client, _, sizes = serve_short_pages(2)
    assert len(client.search("python", limit=100).collect()) == 100
    # 98 came back, so 2 are needed, and 10 is the smallest page search sells.
    assert sizes == [100, 10]
    client, _, sizes = serve_short_pages(1)
    assert len(client.user(id=5).posts(limit=100).collect()) == 100
    assert sizes == [100, 5]


def test_the_rest_of_the_limit_is_spread_evenly_over_the_pages_left():
    client, _, sizes = serve_short_pages(0)
    assert len(client.search("python", limit=250).collect()) == 250
    assert sizes == [84, 83, 83]
    client, _, sizes = serve_short_pages(4)
    assert len(client.search("python", limit=250).collect()) == 250
    # 80 came back and 170 are left, two pages of 85. Then 89 in one page, and
    # the last 4 in the smallest page search sells.
    assert sizes == [84, 85, 89, 10]
    # Archive pages hold up to 500.
    client, _, sizes = serve_short_pages(4)
    assert len(client.search("python", archive=True, limit=600).collect()) == 600
    assert sizes == [300, 304, 10]


def test_pages_after_the_first_keep_to_the_client_page_size():
    client, _, sizes = serve_short_pages(5)
    client.page_size = 50
    assert len(client.search("python", limit=120).collect()) == 120
    assert sizes == [40, 43, 47, 10]


def test_a_max_results_given_by_the_caller_is_kept_on_every_page():
    # As the docstring of posts() advises when exclude makes pages short.
    client, _, sizes = serve_short_pages(80)
    assert len(client.user(id=5).posts(limit=30, params={"max_results": 100}).collect()) == 30
    assert sizes == [100, 100]


def test_without_a_limit_every_page_is_full_size():
    client, _, sizes = serve_short_pages(80, pages=3)
    assert len(client.search("python", limit=None).collect()) == 60
    assert sizes == [100, 100, 100]


@pytest.mark.parametrize(("taken", "expected"), [(98, [100, 10]), (50, [100, 100, 10])])
def test_resuming_after_a_short_page_asks_for_what_is_left(taken, expected):
    client, transport, sizes = serve_short_pages(2)
    query = client.search("python", limit=100)
    iterator = iter(query)
    first = [next(iterator)["id"] for _ in range(taken)]
    rest = [post["id"] for post in query.resume(iterator.checkpoint)]
    assert len(set(first + rest)) == len(first + rest) == 100
    assert sizes == expected
    assert transport.requests[-1].params["pagination_token"] == f"t{len(expected) - 1}"


def test_a_search_stopped_by_its_limit_continues_when_the_limit_is_raised(tmp_path):
    # Every post on a page is billed, so a higher limit must not ask for the first posts again.
    def handle(request):
        start = int(request.params.get("pagination_token", 0))
        end = start + int(request.params["max_results"])
        return json_response(page(*map(str, range(start, end)), next_token=str(end)))

    transport = MockTransport(handle)
    client = X("the-bearer-token", transport=transport)
    instant(client)
    progress = tmp_path / "search.json"

    def run(limit: int) -> list[str]:
        return [post["id"] for post in client.search("python", limit=limit).resumable(progress)]

    assert run(10) == [str(n) for n in range(10)]
    transport.requests.clear()
    assert run(25) == [str(n) for n in range(10, 25)]
    assert [request.params["pagination_token"] for request in transport.requests] == ["10", "20"]
    transport.requests.clear()
    assert run(25) == []
    assert transport.requests == []


def test_a_limit_stops_before_the_next_page():
    client, transport = offline(json_response(page("1", "2", "3", "4", "5", next_token="t1")))
    assert len(client.user(id=5).posts(limit=3).collect()) == 3
    assert len(transport.requests) == 1


def test_lookups_are_split_into_requests_of_100():
    client, transport = offline(*[json_response({"data": []}) for _ in range(3)])
    client.posts(range(250)).collect()
    assert [len(r.params["ids"].split(",")) for r in transport.requests] == [100, 100, 50]
    assert all(r.url == "https://api.x.com/2/tweets" for r in transport.requests)


def test_posts_are_asked_for_in_the_tweet_vocabulary_without_expansions():
    client, transport = offline(json_response(page("1")))
    client.search("python", limit=10).collect()
    assert transport.requests[0].params == {
        "query": "python",
        "max_results": "10",
        "tweet.fields": ",".join(DEFAULT_POST_FIELDS),
    }


def test_the_time_range_of_a_search_is_sent_under_the_apis_names():
    client, transport = offline(json_response(page("1")))
    client.search("python", limit=10, since="2026-12-01", until=date(2026, 12, 8)).collect()
    params = transport.requests[0].params
    assert (params["start_time"], params["end_time"]) == (
        "2026-12-01T00:00:00Z",
        "2026-12-08T00:00:00Z",
    )


def test_what_to_sort_by_is_called_sort_order_by_the_api():
    client, transport = offline(*[json_response(page()) for _ in range(3)])
    client.search("python", limit=10).collect()
    client.search("python", limit=10, sort="relevancy").collect()
    client.search("python", limit=10, params={"sort_order": "relevancy"}).collect()
    orders = [request.params.get("sort_order") for request in transport.requests]
    assert orders == [None, "relevancy", "relevancy"]
    assert all("sort" not in request.params for request in transport.requests)


def test_friendly_keywords_become_api_parameters():
    client, transport = offline(json_response(page("1")), json_response(page("2")))
    client.user(id=5).posts(
        limit=5,
        exclude=["reposts", "replies"],
        since=date(2026, 12, 1),
        until="2026-12-08T12:00:00Z",
        since_id=100,
        fields=["created_at", "lang"],
        expansions=["author_id", "attachments.media_keys"],
        user_fields="username,verified",
        media_fields=["url"],
        params={"poll.fields": ["options"]},
    ).collect()
    assert transport.requests[0].params == {
        "max_results": "5",
        "exclude": "retweets,replies",
        "start_time": "2026-12-01T00:00:00Z",
        "end_time": "2026-12-08T12:00:00Z",
        "since_id": "100",
        "tweet.fields": "created_at,lang",
        "expansions": "author_id,attachments.media_keys",
        "user.fields": "username,verified",
        "media.fields": "url",
        "poll.fields": "options",
    }
    # An empty list asks for X's own minimum of fields.
    client.search("python", limit=10, fields=[]).collect()
    assert transport.requests[1].params == {"query": "python", "max_results": "10"}


@pytest.mark.parametrize(
    "exclude", ["reposts,replies", "reposts, replies", ["reposts", "replies"], ["reposts,replies"]]
)
def test_reposts_are_excluded_as_retweets_however_the_list_is_written(exclude):
    client, transport = offline(json_response(page("1")))
    client.user(id=5).posts(limit=5, exclude=exclude).collect()
    assert transport.requests[0].params["exclude"] == "retweets,replies"


def test_asking_in_the_post_vocabulary_drops_the_default_fields():
    client, transport = offline(json_response(page("1")))
    client.search("python", limit=10, params={"post.fields": ["created_at"]}).collect()
    params = transport.requests[0].params
    assert params["post.fields"] == "created_at"
    assert "tweet.fields" not in params


def test_included_objects_travel_with_the_item_that_refers_to_them():
    body = {
        "data": [
            {
                "id": "1",
                "author_id": "10",
                "referenced_tweets": [{"type": "quoted", "id": "7"}],
                "attachments": {"media_keys": ["3_1"]},
                "entities": {"mentions": [{"start": 0, "end": 4, "username": "bob"}]},
            },
            {"id": "2", "author_id": "11"},
            {"id": "3"},
        ],
        "includes": {
            "users": [
                {"id": "10", "username": "ann"},
                {"id": "11", "username": "cat"},
                {"id": "12", "username": "bob"},
            ],
            "tweets": [{"id": "7", "author_id": "12"}],
            "media": [{"media_key": "3_1", "type": "photo"}],
        },
        "meta": {"result_count": 3},
    }
    client, _ = offline(json_response(body))
    first, second, third = client.search(
        "python", limit=10, expansions="author_id,referenced_tweets.id"
    ).collect()
    assert first["includes"] == {
        "users": [{"id": "10", "username": "ann"}, {"id": "12", "username": "bob"}],
        "tweets": [{"id": "7", "author_id": "12"}],
        "media": [{"media_key": "3_1", "type": "photo"}],
    }
    assert second["includes"] == {"users": [{"id": "11", "username": "cat"}]}
    assert third == {"id": "3"}


def test_a_referenced_posts_author_and_media_come_along_with_it():
    body = {
        "data": [
            {"id": "1", "author_id": "10", "referenced_tweets": [{"type": "quoted", "id": "7"}]},
            {"id": "2", "author_id": "11"},
        ],
        "includes": {
            "users": [
                {"id": "10", "username": "ann"},
                {"id": "11", "username": "cat"},
                {"id": "12", "username": "bob"},
                {"id": "13", "username": "dan"},
            ],
            "tweets": [
                {
                    "id": "7",
                    "author_id": "12",
                    "attachments": {"media_keys": ["3_1"]},
                    "entities": {"mentions": [{"start": 0, "end": 4, "username": "dan"}]},
                }
            ],
            "media": [{"media_key": "3_1", "type": "photo"}],
        },
        "meta": {"result_count": 2},
    }
    client, _ = offline(json_response(body))
    quoting, other = client.search(
        "python",
        limit=10,
        expansions="author_id,referenced_tweets.id,referenced_tweets.id.author_id,"
        "referenced_tweets.id.attachments.media_keys",
    ).collect()
    assert quoting["includes"] == {
        "users": [
            {"id": "10", "username": "ann"},
            {"id": "12", "username": "bob"},
            {"id": "13", "username": "dan"},
        ],
        "tweets": body["includes"]["tweets"],
        "media": [{"media_key": "3_1", "type": "photo"}],
    }
    assert other["includes"] == {"users": [{"id": "11", "username": "cat"}]}
    # In the other vocabulary the included posts are under ``posts``.
    renamed = {**body, "includes": {**body["includes"], "posts": body["includes"]["tweets"]}}
    del renamed["includes"]["tweets"]
    client, _ = offline(json_response(renamed))
    quoting = client.search("python", limit=10, params={"post.fields": "author_id"}).first()
    assert [user["id"] for user in quoting["includes"]["users"]] == ["10", "12", "13"]
    assert quoting["includes"]["media"] == [{"media_key": "3_1", "type": "photo"}]


def test_archive_search_is_spaced_a_second_apart():
    client, transport = offline(
        json_response(page("1", next_token="t1")),
        json_response(page("2")),
        json_response(page("3")),
    )
    assert len(client.search("python", archive=True, limit=None).collect()) == 2
    assert client._sleep.__self__.sleeps == [1.0]
    assert transport.requests[0].url == "https://api.x.com/2/tweets/search/all"
    assert transport.requests[0].params["max_results"] == "500"
    # X caps these pages at 100 when they carry context annotations.
    client.search("python", archive=True, limit=None, fields="context_annotations").collect()
    assert transport.requests[2].params["max_results"] == "100"


def test_the_cap_for_context_annotations_holds_in_the_post_vocabulary():
    client, transport = offline(json_response(page("1")))
    client.search(
        "python", archive=True, limit=None, params={"post.fields": "context_annotations"}
    ).collect()
    assert transport.requests[0].params["max_results"] == "100"


def test_archive_searches_running_together_on_one_client_are_spaced_out():
    class Awaiting(MockTransport):
        async def asend(self, request):
            await asyncio.sleep(0)
            return self._answer(request)

    window = {"x-rate-limit-remaining": "290", "x-rate-limit-reset": "1000900"}
    transport = Awaiting(lambda request: json_response(page("1"), headers=window))
    client = X("the-bearer-token", transport=transport)
    clock = instant(client)

    async def together():
        await asyncio.gather(
            *(client.search(f"q{n}", archive=True, limit=10).acollect() for n in range(3))
        )

    asyncio.run(together())
    assert len(transport.requests) == 3
    assert clock.sleeps == [1.0, 1.0]
    # What X reported, not the spacing.
    assert client.stats.remaining == 290


def test_a_throttle_with_requests_left_in_the_window_is_not_waited_out_to_the_reset():
    # The archive's one request a second can throttle while the 15-minute
    # window still has requests, and its reset is then no measure of the wait.
    client, transport = offline()
    headers = {"x-rate-limit-remaining": "280", "x-rate-limit-reset": str(client._time() + 850)}
    busy = {"title": "Too Many Requests", "type": "about:blank", "status": 429}
    transport._queue.extend([json_response(busy, 429, headers), json_response(page("1"))])
    assert client.search("python", archive=True, limit=10).collect() == [{"id": "1"}]
    assert client._sleep.__self__.sleeps[0] < 60
    assert client.stats.remaining == 280


def test_a_user_given_by_id_is_not_looked_up():
    client, transport = offline(json_response(page("1")))
    assert client.user(id=5).posts(limit=5).collect() == [{"id": "1"}]
    assert [r.url for r in transport.requests] == ["https://api.x.com/2/users/5/tweets"]


def test_an_id_stays_one_segment_of_the_path_on_its_edges_too():
    client, transport = offline(json_response({"data": {"id": "7"}}), json_response(page("1")))
    client.user(id="5/../7").collect()
    client.user(id="5/../7").posts(limit=5).collect()
    assert [r.url for r in transport.requests] == [
        "https://api.x.com/2/users/5%2F..%2F7",
        "https://api.x.com/2/users/5%2F..%2F7/tweets",
    ]


def test_call_uses_the_names_in_the_openapi_description():
    client, transport = offline(
        json_response(page("1", "2", next_token="t1")), json_response(page("3")), spec=SPEC
    )
    posts = client.call(
        "getUsersPosts", id="5", max_results=5, post_fields=["created_at", "lang"], limit=None
    )
    assert [post["id"] for post in posts] == ["1", "2", "3"]
    first, second = transport.requests
    assert first.url == "https://api.x.com/2/users/5/tweets"
    assert first.params == {"max_results": "5", "post.fields": "created_at,lang"}
    assert second.params["pagination_token"] == "t1"
    with pytest.raises(ConfigurationError, match="no parameter 'tweet_fields'"):
        client.call("getUsersPosts", id="5", tweet_fields=["created_at"], limit=5).collect()


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://gateway.example/2", "https://gateway.example/2/users/5/tweets"),
        ("https://gateway.example/x/2/", "https://gateway.example/x/2/users/5/tweets"),
    ],
)
def test_call_with_another_base_url_names_the_version_once(base_url, expected):
    client, transport = offline(
        json_response(page("1")), json_response(page("2")), spec=SPEC, base_url=base_url
    )
    client.user(id=5).posts(limit=5).collect()
    client.call("getUsersPosts", id="5", limit=None).collect()
    assert [r.url for r in transport.requests] == [expected, expected]


def test_a_list_from_any_endpoint_needs_a_limit():
    client, transport = offline(spec=SPEC)
    with pytest.raises(TypeError, match="'limit'"):
        client.paginate("users/5/followers")
    query = client.call("getUsersPosts", id="5")
    with pytest.raises(ConfigurationError, match=r"getUsersPosts has pages.*needs a limit"):
        query.collect()
    with pytest.raises(ConfigurationError, match="needs a limit"):
        query.limit(5).collect()
    assert transport.requests == []


def test_a_lookup_from_any_endpoint_needs_no_limit():
    client, transport = offline(json_response({"data": {"id": "5"}}), spec=SPEC)
    assert client.call("getUsersById", id="5").one() == {"id": "5"}
    assert transport.requests[0].url == "https://api.x.com/2/users/5"


@pytest.mark.parametrize("limit", ["2", "none"])
@pytest.mark.parametrize("words", ["paginate users/5/tweets", "call getUsersPosts id=5"])
def test_the_command_asks_for_a_limit_on_any_endpoint(monkeypatch, words, limit):
    client, transport = offline(
        json_response(page("1", "2", next_token="t1")), json_response(page("3")), spec=SPEC
    )
    monkeypatch.setattr(X, "from_env", lambda **options: client)

    def run(*options):
        out, err = io.StringIO(), io.StringIO()
        return main(["x", *words.split(), *options], stdout=out, stderr=err), out, err

    status, out, err = run()
    assert (status, out.getvalue(), transport.requests) == (2, "", [])
    assert "limit" in err.getvalue()
    status, out, _ = run("--limit", limit)
    assert status == 0
    assert len(out.getvalue().splitlines()) == (2 if limit == "2" else 3)


def test_a_total_is_a_limit_for_the_command(monkeypatch):
    client, _ = offline(json_response(page("1", "2", next_token="t1")), spec=SPEC)
    monkeypatch.setattr(X, "from_env", lambda **options: client)
    out = io.StringIO()
    words = ["x", "paginate", "users/5/tweets", "--total", "1"]
    assert main(words, stdout=out, stderr=io.StringIO()) == 0
    assert len(out.getvalue().splitlines()) == 1


@pytest.mark.parametrize(
    ("base", "url"),
    [
        ("https://api.x.com/2", "tweets/search/stream"),
        ("https://api.x.com/2", "/activity/stream/"),
        ("https://api.x.com/2", "https://api.x.com/2/tweets/firehose/stream/lang/en"),
        ("https://api.x.com", "2/likes/compliance/stream"),
        ("https://api.x.com/2", "powerstream"),
        ("https://api.x.com", "https://api.x.com/2/powerstream"),
        ("https://gateway.example/x/2", "https://gateway.example/x/2/tweets/sample10/stream"),
    ],
)
def test_a_stream_is_refused_on_every_way_to_an_endpoint(mode, fetch, collect, base, url):
    client, transport = offline(spec=SPEC, base_url=base)

    def send():
        request = Request.get(url)
        return client.send(request) if mode == "sync" else asyncio.run(client.asend(request))

    for ask in (
        send,
        lambda: fetch(client, url),
        lambda: collect(client.paginate(url, limit=1)),
        lambda: collect(client.call("streamPosts", limit=1)),
        lambda: collect(client.call("streamPosts")),
        lambda: collect(client.call("streamPostsFirehose")),
        lambda: collect(client.call("streamPostsFirehose", partition=1)),
    ):
        with pytest.raises(ConfigurationError, match=r"stream\S* is a stream.*not supported"):
            ask()
    assert transport.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "tweets/search/stream/rules",
        "tweets/search/stream/rules/counts",
        "sources/5/stream_key",
        "users/by/username/stream",
        "powerstream/rules",
        "users/by/username/powerstream",
    ],
)
def test_a_path_that_only_looks_like_a_stream_is_asked_for(fetch, path):
    client, transport = offline(json_response({"data": {"id": "5"}}))
    assert fetch(client, path) == {"data": {"id": "5"}}
    assert [r.url for r in transport.requests] == [f"https://api.x.com/2/{path}"]


@pytest.mark.parametrize(
    "words",
    [
        "call streamPosts",
        "fetch tweets/search/stream",
        "paginate tweets/search/stream --limit 5",
    ],
)
def test_the_command_refuses_a_stream_in_one_line(monkeypatch, words):
    client, transport = offline(spec=SPEC)
    monkeypatch.setattr(X, "from_env", lambda **options: client)
    out, err = io.StringIO(), io.StringIO()
    assert main(["x", *words.split()], stdout=out, stderr=err) == 2
    assert (out.getvalue(), transport.requests) == ("", [])
    (line,) = err.getvalue().splitlines()
    assert line.startswith("socialreaper: tweets/search/stream is a stream")


def test_query_types():
    client = X("token")
    assert isinstance(client.user("someone"), Users)
    assert isinstance(client.users(["someone"], ids=[1]), Users)
    assert isinstance(client.user("someone").posts(limit=5), Posts)
    assert isinstance(client.post(1), Posts)
    assert isinstance(client.posts([1, 2]), Posts)
    assert isinstance(client.search("python", limit=10), Posts)
