"""Threads.

The token in ``.env`` had expired when this module was written. The cassettes
behind the first half were therefore written by hand from Meta's documented
response shapes, except the two oEmbed ones, which are recordings of the real
API. Those with made-up accounts only are in ``tests/handwritten``. The rest
are not in git, and without them their tests are skipped. ``pytest
tests/test_threads.py --record`` makes recordings, which are then used instead,
once ``.env`` has a working token: the account needs five posts or more, and
the assertions allow for whatever else it has.
``ANONYMISE`` replaces that account, and everyone but @meta, before a
recording is saved.

The second half uses hand-written responses. The error bodies are the real
API's wherever one could be captured, and say so where they could not.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime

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
    ResponseError,
)
from socialreaper.platforms.threads import (
    OWN_REPLY_FIELDS,
    POST_FIELDS,
    POST_METRICS,
    POST_OR_REPLY_FIELDS,
    REPLY_FIELDS,
    USER_FIELDS,
    USER_METRICS,
    Posts,
    Profiles,
    Threads,
    Users,
)
from socialreaper.testing import MockTransport, instant, json_response

from .anonymiser import Anonymiser, Rule

API = "https://graph.threads.com/v1.0"
META_POST = "https://www.threads.com/@meta/post/DDzbnVKx57R"


def _post(item) -> bool:
    return "id" in item and bool(item.keys() & {"permalink", "media_type", "timestamp"})


ANONYMISE = Anonymiser(
    # A post. Its permalink has the author's username in it.
    Rule(
        _post,
        ids=["id", "shortcode"],
        handles=["username"],
        text=["text", "alt_text"],
        urls=["permalink", "media_url", "thumbnail_url", "gif_url"],
        clear=["link_attachment_url"],
    ),
    # A profile: the account in .env, or one looked up by its username.
    Rule(
        lambda item: "username" in item,
        ids=["id"],
        handles=["username"],
        names=["name"],
        text=["threads_biography", "biography"],
        urls=["threads_profile_picture_url", "profile_picture_url"],
    ),
    # A post given only by its id, such as the one a reply answers.
    Rule(lambda item: set(item) == {"id"}, ids=["id"]),
    # A metric of the account in .env, whose id starts with the account's own.
    Rule(lambda item: "period" in item and "name" in item, clear=["id"]),
    # A link that people clicked in the account's posts.
    Rule(lambda item: "link_url" in item, clear=["link_url"]),
    keep=["meta"],
)


@pytest.fixture
def threads(make_client) -> Threads:
    return make_client(Threads, anonymise=ANONYMISE, access_token="test-token")


def recorded_paths(client: Threads) -> list[str]:
    """The paths of the requests a replayed test could draw on, in order."""
    cassette = client._transport.cassette
    return [i["request"]["url"].removeprefix(API + "/") for i in cassette.interactions]


def test_me(threads, first):
    me = first(threads.me())
    assert {"id", "username"} <= me.keys()
    assert me.keys() <= set(USER_FIELDS)


def test_my_threads_follow_pages(threads, collect, mode):
    threads.page_size = 2
    posts = collect(threads.me().posts(limit=5))
    assert len(posts) == 5
    assert len({post["id"] for post in posts}) == 5
    assert {"media_type", "permalink", "username", "timestamp", "has_replies"} <= posts[0].keys()
    assert all(post["media_product_type"] == "THREADS" for post in posts)
    if mode == "sync" and hasattr(threads._transport, "cassette"):
        assert recorded_paths(threads) == ["me/threads"] * 3


def test_my_threads_in_a_date_range(threads, collect):
    posts = collect(threads.me().posts(since="2026-01-01", until="2026-12-01", limit=3))
    assert len(posts) <= 3
    assert all("2026-01-01" <= post["timestamp"] < "2026-12-01" for post in posts)


def test_my_replies_and_mentions(threads, collect):
    replies = collect(threads.me().replies(limit=2))
    assert len(replies) <= 2
    assert all(reply["is_reply"] and "root_post" in reply for reply in replies)
    mentions = collect(threads.me().mentions(limit=2))
    assert len(mentions) <= 2
    assert all({"id", "timestamp"} <= mention.keys() for mention in mentions)


def test_my_insights(threads, collect):
    metrics = collect(threads.me().insights())
    assert {metric["name"] for metric in metrics} <= set(USER_METRICS)
    valued = [metric for metric in metrics if metric["name"] != "clicks"]
    assert all(metric.keys() & {"values", "total_value"} for metric in valued)
    # Without a click on a link, the metric comes without a value.
    assert all(metric["link_total_values"] for metric in metrics if "link_total_values" in metric)


def test_thread_and_its_replies(threads, collect, first):
    newest = first(threads.me().posts(limit=1))
    (post,) = collect(threads.post(newest["id"]))
    assert post["id"] == newest["id"]
    assert post["permalink"] == newest["permalink"]
    replies = collect(threads.post(newest["id"]).replies(limit=3))
    assert len(replies) <= 3
    assert all(reply["replied_to"]["id"] == newest["id"] for reply in replies)


def test_thread_by_id_goes_straight_to_the_edge(threads, collect, first, mode):
    newest = first(threads.me().posts(limit=1))
    replies = collect(threads.post(newest["id"]).replies(limit=2))
    assert len(replies) <= 2
    if mode == "sync" and hasattr(threads._transport, "cassette"):
        assert newest["id"] not in recorded_paths(threads)


def test_conversations_of_my_threads(threads, collect):
    query = threads.me().posts(limit=2).conversation(limit=3, order="asc")
    replies = collect(query.with_parent("thread_id"))
    assert len(replies) <= 6
    assert len({reply["thread_id"] for reply in replies}) <= 2
    assert all(reply["root_post"]["id"] == reply["thread_id"] for reply in replies)
    for thread in {reply["thread_id"] for reply in replies}:
        times = [reply["timestamp"] for reply in replies if reply["thread_id"] == thread]
        assert times == sorted(times)


def test_thread_insights(threads, collect, first):
    newest = first(threads.me().posts(limit=1))
    metrics = collect(threads.post(newest["id"]).insights())
    assert {metric["name"] for metric in metrics} <= set(POST_METRICS)
    assert all("values" in metric for metric in metrics)


def test_search(threads, collect):
    posts = collect(threads.search("today", type="recent", limit=3))
    assert len(posts) <= 3
    assert all({"id", "timestamp", "username"} <= post.keys() for post in posts)
    tagged = collect(threads.search("Mondays", mode="tag", limit=2))
    assert len(tagged) <= 2
    assert all(post.get("topic_tag") for post in tagged)


def test_profile_and_its_threads(threads, collect, first):
    profile = first(threads.profile("meta"))
    assert profile["username"] == "meta"
    assert profile["is_verified"] is True
    assert profile["follower_count"] > 0
    threads.page_size = 2
    posts = collect(threads.profile("meta").posts(limit=3))
    assert len(posts) == 3
    assert all(post["username"] == "meta" for post in posts)


def test_missing_thread(threads, first):
    with pytest.raises(NotFoundError, match="does not exist") as caught:
        first(threads.post("10000000000000001"))
    assert caught.value.code == 100


def test_oembed(threads, first):
    embed = first(threads.oembed(META_POST))
    assert embed["type"] == "rich"
    assert embed["provider_name"] == "Threads"
    assert "DDzbnVKx57R" in embed["html"]
    assert isinstance(embed["width"], int)


def test_missing_embed(threads, first):
    with pytest.raises(NotFoundError, match="does not exist") as caught:
        first(threads.oembed("https://www.threads.com/@meta/post/ZZZZnotreal000"))
    assert caught.value.code == 24
    assert caught.value.status == 400


def test_generic_calls(threads, fetch, collect):
    me = fetch(threads, "me", params={"fields": "id,username"})
    assert me.keys() == {"id", "username"}
    posts = collect(threads.paginate("me/threads", params={"fields": "id", "limit": 2}, limit=3))
    assert len(posts) == 3
    assert all(post.keys() == {"id"} for post in posts)


def test_resume_part_way_through(threads):
    threads.page_size = 2
    query = threads.me().posts(limit=4)
    everything = [post["id"] for post in query]
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(3)]
    rest = [post["id"] for post in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------

# Captured from graph.threads.net on 2026-12-16, with invented trace ids and times.
EXPIRED = {
    "error": {
        "message": (
            "Error validating access token: Session has expired on Thursday, 01-Jan-26 "
            "00:00:00 PST. The current time is Friday, 02-Jan-26 00:00:00 PST."
        ),
        "code": 190,
        "type": "OAuthException",
        "error_subcode": 0,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
UNREADABLE = {
    "error": {
        "message": "Failed to decode",
        "code": 190,
        "type": "OAuthException",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
NO_TOKEN = {
    "error": {
        "message": "Invalid OAuth 2.0 Access Token",
        "code": 190,
        "type": "OAuthException",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
NO_EMBED = {
    "error": {
        "message": "The requested resource does not exist",
        "code": 24,
        "type": "OAuthException",
        "error_subcode": 4279056,
        "is_transient": False,
        "error_user_msg": (
            "The requested media could not be embedded either because it does not exist or "
            "you don't have permission to embed it."
        ),
        "error_user_title": "Media not found",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
BAD_VALUE = {
    "error": {
        "message": "maxwidth",
        "code": 100,
        "type": "OAuthException",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
NO_PARAMETER = {
    "error": {
        "message": "The parameter url is required.",
        "code": 100,
        "type": "THApiException",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
# As reported in github.com/fbsamples/threads_api issue 27; not captured here.
NO_OBJECT = {
    "error": {
        "message": (
            "Unsupported get request. Object with ID 'zuck' does not exist, cannot be loaded "
            "due to missing permissions, or does not support this operation"
        ),
        "type": "THApiException",
        "code": 100,
        "error_subcode": 33,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
# For looking up a profile without App Review.
NOT_ALLOWED = {
    "error": {
        "message": "Application does not have permission for this action",
        "type": "THApiException",
        "code": 10,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}


# For a post of somebody without a role on an app that is not published.
DEV_MODE = {
    "error": {
        "message": "The app associated with this request is in dev mode.",
        "code": 100,
        "type": "OAuthException",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}


# No throttled answer was captured. The codes are the Graph API's documented
# ones and the messages are placeholders.
def throttled(code: int) -> dict:
    return {
        "error": {
            "message": f"(#{code}) Application request limit reached",
            "type": "OAuthException",
            "code": code,
            "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
        }
    }


def usage(minutes: int) -> dict[str, str]:
    """The usage header as Meta's rate limit documentation gives it."""
    record = {
        "type": "threads",
        "call_count": 100 if minutes else 12,
        "total_cputime": 20,
        "total_time": 20,
        "estimated_time_to_regain_access": minutes,
    }
    return {"X-Business-Use-Case-Usage": json.dumps({"25010000000000001": [record]})}


def page(*ids: str, after: str | None = None, **paging) -> dict:
    body: dict = {"data": [{"id": id} for id in ids]}
    if after:
        body["paging"] = {"cursors": {"before": "b", "after": after}, **paging}
    return body


def offline(*responses, **options) -> tuple[Threads, MockTransport]:
    transport = MockTransport(list(responses))
    client = Threads("the-token", transport=transport, **options)
    instant(client)
    return client, transport


def sleeps(client: Threads) -> list[float]:
    return client._sleep.__self__.sleeps


def test_the_token_is_sent_as_a_bearer_header():
    client, transport = offline(json_response({"id": "1"}))
    assert client.me().collect() == [{"id": "1"}]
    (request,) = transport.requests
    assert request.url == f"{API}/me"
    assert request.params == {"fields": ",".join(USER_FIELDS)}
    assert request.headers["Authorization"] == "Bearer the-token"


def test_oembed_is_sent_without_the_token():
    client, transport = offline(json_response({"type": "rich", "html": "<blockquote>"}))
    (embed,) = client.oembed(META_POST, max_width=400, theme="dark").collect()
    assert embed["type"] == "rich"
    (request,) = transport.requests
    assert request.url == f"{API}/oembed"
    assert request.params == {"url": META_POST, "maxwidth": "400", "theme": "dark"}
    assert "Authorization" not in request.headers


def test_the_token_stays_on_the_threads_hosts():
    client, transport = offline(json_response({}), json_response({}), json_response({}))
    client.fetch("https://example.com/v1.0/me")
    client.fetch("https://graph.threads.net/v1.0/me")
    client.fetch("me")
    elsewhere, other_host, own = transport.requests
    assert "Authorization" not in elsewhere.headers
    assert other_host.headers["Authorization"] == "Bearer the-token"
    assert own.headers["Authorization"] == "Bearer the-token"


def test_version_and_base_url():
    client, transport = offline(
        json_response({"id": "1"}), api_version="v2.0", base_url="https://graph.threads.net/"
    )
    client.me().collect()
    assert transport.requests[0].url == "https://graph.threads.net/v2.0/me"
    assert transport.requests[0].headers["Authorization"] == "Bearer the-token"

    client, transport = offline(json_response({"id": "1"}), base_url="http://localhost:8080")
    client.me().collect()
    assert transport.requests[0].url == "http://localhost:8080/v1.0/me"
    assert transport.requests[0].headers["Authorization"] == "Bearer the-token"

    # A path that names its version keeps it, and no version means no segment.
    client, transport = offline(json_response({}), json_response({}))
    client.fetch("v1.0/me")
    client.fetch("/me/threads")
    assert [r.url for r in transport.requests] == [f"{API}/me", f"{API}/me/threads"]
    client, transport = offline(json_response({"id": "1"}), api_version="")
    client.me().collect()
    assert transport.requests[0].url == "https://graph.threads.com/me"


def test_arguments_are_checked():
    with pytest.raises(ConfigurationError, match="access_token"):
        Threads("")
    client = Threads("the-token")
    for not_an_id in (META_POST, "DDzbnVKx57R", "me/threads"):
        with pytest.raises(ConfigurationError, match="numeric id"):
            client.post(not_an_id)
    assert isinstance(client.post(17890000000000001), Posts)


@pytest.mark.parametrize("status", [401, 400])
def test_an_expired_token(status):
    # The same body comes as a 401 when the token was a header and a 400 when a parameter.
    client, transport = offline(json_response(EXPIRED, status))
    with pytest.raises(AuthenticationError, match="Session has expired") as caught:
        client.me().posts().collect()
    assert caught.value.code == 190
    assert caught.value.status == status
    assert "the-token" not in str(caught.value)
    assert len(transport.requests) == 1


@pytest.mark.parametrize(("body", "status"), [(UNREADABLE, 401), (NO_TOKEN, 400)])
def test_a_token_the_api_cannot_read(body, status):
    client, _ = offline(json_response(body, status))
    with pytest.raises(AuthenticationError, match=body["error"]["message"]):
        client.me().collect()


def test_a_missing_embed():
    client, _ = offline(json_response(NO_EMBED, 400))
    with pytest.raises(NotFoundError, match="does not exist") as caught:
        client.oembed("https://www.threads.com/@meta/post/ZZZZnotreal000").collect()
    assert (caught.value.status, caught.value.code) == (400, 24)


def test_a_missing_object():
    client, _ = offline(json_response(NO_OBJECT, 400))
    with pytest.raises(NotFoundError, match="Unsupported get request"):
        client.post("1").collect()


def test_a_bad_parameter():
    client, _ = offline(json_response(BAD_VALUE, 400), json_response(NO_PARAMETER, 400))
    with pytest.raises(BadRequestError, match="invalid parameter: maxwidth") as caught:
        client.oembed(META_POST, max_width=10).collect()
    assert caught.value.code == 100
    with pytest.raises(BadRequestError, match="The parameter url is required"):
        client.fetch("oembed")


def test_a_missing_permission():
    client, transport = offline(json_response(NOT_ALLOWED, 400))
    with pytest.raises(ForbiddenError, match="does not have permission") as caught:
        client.profile("natgeo").collect()
    assert caught.value.code == 10
    assert len(transport.requests) == 1


def test_one_unreadable_thread_can_be_skipped():
    client, transport = offline(
        json_response(page("1", "2")),
        json_response(NOT_ALLOWED, 400),
        json_response(page("r1")),
    )
    replies = client.search("coffee").replies().skip_errors().collect()
    assert replies == [{"id": "r1"}]
    assert [r.url.removeprefix(API) for r in transport.requests] == [
        "/keyword_search",
        "/1/replies",
        "/2/replies",
    ]


def test_a_post_that_an_unpublished_app_may_not_read():
    client, _ = offline(json_response(DEV_MODE, 400))
    with pytest.raises(ForbiddenError, match="in dev mode") as caught:
        client.post("1").collect()
    assert caught.value.code == 100


def test_refused_replies_are_an_empty_answer():
    empty = json_response(text="")
    client, _ = offline(empty, json_response(page("1", "2")), empty, json_response(page("r1")))
    with pytest.raises(ForbiddenError, match="may not read the replies"):
        client.post("1").replies().collect()
    replies = client.profile("meta").posts().replies().skip_errors().collect()
    assert replies == [{"id": "r1"}]


def test_another_empty_answer_is_not_a_refusal():
    client, _ = offline(json_response(text=""))
    with pytest.raises(ResponseError, match="expected JSON") as caught:
        client.me().replies().collect()
    assert not isinstance(caught.value, ForbiddenError)


def test_an_error_in_a_200_answer_is_still_an_error():
    client, _ = offline(json_response(NOT_ALLOWED, 200))
    with pytest.raises(ForbiddenError):
        client.profile("natgeo").collect()


def test_a_temporary_failure_is_retried():
    # A placeholder body: the Graph API documents code 2 as a temporary failure.
    failure = {"error": {"message": "Service temporarily unavailable", "code": 2}}
    client, transport = offline(json_response(failure, 500), json_response(page("1")))
    assert client.me().posts().collect() == [{"id": "1"}]
    assert len(transport.requests) == 2
    assert sleeps(client) == [1.0]


def test_throttling_waits_as_long_as_the_usage_header_says():
    client, transport = offline(
        json_response(throttled(4), 400, usage(minutes=2)), json_response(page("1"))
    )
    assert client.me().posts().collect() == [{"id": "1"}]
    assert sleeps(client) == [120.0]
    assert len(transport.requests) == 2


def test_throttling_without_a_time_backs_off():
    client, _ = offline(json_response(throttled(17), 400), json_response(page("1")))
    assert client.me().posts().collect() == [{"id": "1"}]
    assert sleeps(client) == [5.0]


def test_a_wait_longer_than_max_wait_is_raised():
    client, transport = offline(json_response(throttled(80001), 400, usage(minutes=30)))
    with pytest.raises(RateLimitError) as caught:
        client.me().posts().collect()
    assert not isinstance(caught.value, QuotaExceededError)
    assert caught.value.retry_after == 1800.0
    assert sleeps(client) == []
    assert len(transport.requests) == 1


def test_a_usage_header_that_reports_throttling_delays_the_next_request():
    client, _ = offline(
        json_response(page("1"), headers=usage(minutes=0)),
        json_response(page("2"), headers=usage(minutes=1)),
        json_response(page("3")),
    )
    client.me().posts().collect()
    client.me().posts().collect()
    assert sleeps(client) == []
    client.me().posts().collect()
    assert sleeps(client) == [60.0]


@pytest.mark.parametrize(
    "run",
    [
        lambda client: client.search("coffee").collect(),
        lambda client: client.profile("meta").collect(),
        lambda client: client.profile("meta").posts().collect(),
    ],
)
def test_a_used_up_search_or_profile_allowance_is_a_quota_error(run):
    client, transport = offline(json_response(throttled(613), 400))
    with pytest.raises(QuotaExceededError, match="limit reached"):
        run(client)
    assert sleeps(client) == []
    assert len(transport.requests) == 1


def test_the_next_page_is_built_from_the_cursor():
    # paging.next, where the API sends it, carries the access token.
    link = f"{API}/me/threads?access_token=the-token&fields=id&limit=2&after=from-the-link"
    client, transport = offline(
        json_response(page("1", "2", after="a1", next=link)),
        json_response(page("3", after="a2")),
        json_response({"data": []}),
        page_size=2,
    )
    iterator = iter(client.me().posts(fields="id"))
    assert next(iterator) == {"id": "1"}
    assert next(iterator) == {"id": "2"}
    assert "the-token" not in json.dumps(iterator.checkpoint)
    assert [post["id"] for post in iterator] == ["3"]
    first, second, third = transport.requests
    assert first.params == {"fields": "id", "limit": "2"}
    assert second.url == f"{API}/me/threads"
    assert second.params == {"fields": "id", "limit": "2", "after": "a1"}
    assert third.params["after"] == "a2"


def test_paging_links_lose_the_token():
    link = f"{API}/me/threads?access_token=the-token&limit=2&after=QVFI"
    nested = {"data": [{"id": "c1"}], "paging": {"cursors": {"after": "x"}, "next": link}}
    body = {"data": [{"id": "1", "children": nested}], "paging": {"next": link}}
    client, _ = offline(json_response(body), json_response(body), json_response(body))
    answers = [
        client.fetch("me/threads"),
        asyncio.run(client.afetch("me/threads")),
        {"data": client.me().posts().collect()},
    ]
    for answer in answers:
        assert "the-token" not in json.dumps(answer)
        assert (
            answer["data"][0]["children"]["paging"]["next"]
            == f"{API}/me/threads?limit=2&after=QVFI"
        )

    # An endpoint that answers with a bare list of items.
    client, _ = offline(json_response([{"id": "1", "children": nested}]))
    (item,) = client.paginate("me/whatever").collect()
    assert "the-token" not in json.dumps(item)
    assert item["children"]["paging"]["next"] == f"{API}/me/threads?limit=2&after=QVFI"


def test_a_list_without_paging_ends():
    client, transport = offline(json_response({"data": [{"id": "1"}, {"id": "2"}]}))
    assert len(client.me().mentions().collect()) == 2
    assert len(transport.requests) == 1


def test_page_size_comes_from_limit():
    cases = [
        ({}, None, "100"),
        ({"limit": 3}, None, "3"),
        ({"limit": 500}, None, "100"),
        ({}, 10, "10"),
        ({"limit": 50}, 10, "10"),
        ({"limit": 5}, 10, "5"),
        ({}, 500, "100"),
    ]
    for arguments, page_size, expected in cases:
        client, transport = offline(json_response({"data": []}), page_size=page_size)
        client.me().posts(**arguments).collect()
        assert transport.requests[0].params["limit"] == expected


def test_times_are_sent_as_unix_seconds():
    client, transport = offline(json_response({"data": []}), json_response({"data": []}))
    client.me().posts(
        since=date(2026, 11, 1), until=datetime(2026, 12, 1, 12, tzinfo=UTC)
    ).collect()
    assert transport.requests[0].params["since"] == "1793491200"
    assert transport.requests[0].params["until"] == "1796126400"
    client.me().replies(since="2026-11-01", until=1796126400).collect()
    assert transport.requests[1].params["since"] == "2026-11-01"
    assert transport.requests[1].params["until"] == "1796126400"


def test_default_fields_differ_by_edge_and_can_be_replaced():
    client, transport = offline(*[json_response({"data": []}) for _ in range(6)])
    client.me().posts().collect()
    client.me().replies().collect()
    client.post("7").replies().collect()
    client.post("7").conversation(fields=["id", "text"]).collect()
    client.search("coffee", fields="id,text").collect()
    client.profile("meta").posts().collect()
    asked = [request.params["fields"] for request in transport.requests]
    assert asked == [
        ",".join(POST_FIELDS),
        ",".join(OWN_REPLY_FIELDS),
        ",".join(REPLY_FIELDS),
        "id,text",
        "id,text",
        ",".join(POST_FIELDS),
    ]
    assert "hide_status" in REPLY_FIELDS
    assert "hide_status" not in OWN_REPLY_FIELDS
    assert set(POST_OR_REPLY_FIELDS) - set(POST_FIELDS) == {"is_reply", "root_post", "replied_to"}


def test_search_parameters():
    client, transport = offline(json_response({"data": []}), json_response({"data": []}))
    client.search(
        "coffee", type="recent", mode="tag", media_type="image", author="@meta", limit=10
    ).collect()
    assert transport.requests[0].url == f"{API}/keyword_search"
    assert transport.requests[0].params == {
        "q": "coffee",
        "search_type": "RECENT",
        "search_mode": "TAG",
        "media_type": "IMAGE",
        "author_username": "meta",
        "limit": "10",
        "fields": ",".join(POST_OR_REPLY_FIELDS),
    }
    # Parameters given under the API's own names win.
    client.search("coffee", params={"search_type": "RECENT"}).collect()
    assert transport.requests[1].params["search_type"] == "RECENT"
    assert transport.requests[1].params["search_mode"] == "KEYWORD"


def test_replies_come_in_the_order_asked_for():
    client, transport = offline(*[json_response({"data": []}) for _ in range(4)])
    client.post("7").replies().collect()
    client.post("7").conversation(order="asc", limit=5).collect()
    newest, oldest = transport.requests
    assert newest.url == f"{API}/7/replies"
    assert newest.params["reverse"] == "true"
    assert oldest.url == f"{API}/7/conversation"
    assert oldest.params["reverse"] == "false"
    assert oldest.params["limit"] == "5"
    client.post("7").replies(order="desc").collect()
    # The API's own name for it.
    client.post("7").replies(params={"reverse": False}).collect()
    assert [request.params["reverse"] for request in transport.requests[2:]] == ["true", "false"]
    assert all("order" not in request.params for request in transport.requests)


@pytest.mark.parametrize("order", ["oldest", "ASC", True, None])
def test_an_order_is_asc_or_desc(order):
    client, transport = offline()
    for step in (client.post("7").replies, client.post("7").conversation):
        with pytest.raises(ConfigurationError, match='order must be "asc" or "desc"'):
            step(order=order)
    assert transport.requests == []


def test_posts_without_replies_cost_no_request():
    posts = {"data": [{"id": "1", "has_replies": False}, {"id": "2", "has_replies": True}]}
    client, transport = offline(json_response(posts), json_response(page("r1")))
    assert client.me().posts().replies().collect() == [{"id": "r1"}]
    assert [r.url.removeprefix(API) for r in transport.requests] == ["/me/threads", "/2/replies"]


def test_the_place_among_replies_waits_while_a_post_without_any_comes_first():
    client, _ = offline(
        json_response({"data": [{"id": "300", "has_replies": True}]}),
        json_response(page("r0", "r1", after="p2")),
    )
    iterator = iter(client.me().posts().conversation())
    assert next(iterator) == {"id": "r0"}
    saved = iterator.checkpoint
    # Before the next run the account publishes a post that nobody has answered yet.
    posts = [{"id": "400", "has_replies": False}, {"id": "300", "has_replies": True}]
    client, transport = offline(json_response({"data": posts}), json_response(page("r0", "r1")))
    query = client.me().posts().conversation().resume(saved)
    assert [reply["id"] for reply in query] == ["r1"]
    assert [r.url.removeprefix(API) for r in transport.requests] == [
        "/me/threads",
        "/300/conversation",
    ]


def test_replies_of_replies_chain():
    client, transport = offline(
        json_response({"data": [{"id": "r1", "has_replies": True}]}),
        json_response(page("n1")),
    )
    assert client.post("7").replies().replies().collect() == [{"id": "n1"}]
    assert [r.url.removeprefix(API) for r in transport.requests] == ["/7/replies", "/r1/replies"]


def test_profile_posts_skip_the_lookup():
    client, transport = offline(json_response(page("1", "2")))
    posts = client.profile("@meta").posts(limit=2).with_parent("profile").collect()
    assert posts == [{"id": "1", "profile": "meta"}, {"id": "2", "profile": "meta"}]
    (request,) = transport.requests
    assert request.url == f"{API}/profile_posts"
    assert request.params["username"] == "meta"
    assert request.params["limit"] == "2"


def test_a_profile_is_one_item():
    profile = {"username": "someone", "name": "Someone", "follower_count": 120}
    client, transport = offline(json_response(profile))
    assert client.profile("@someone").collect() == [profile]
    (request,) = transport.requests
    assert request.url == f"{API}/profile_lookup"
    assert request.params == {"username": "someone"}


def test_an_empty_profile_is_missing():
    client, _ = offline(json_response({}))
    with pytest.raises(NotFoundError, match="no such profile"):
        client.profile("nobody").collect()


def test_insights_by_the_apis_own_name():
    client, transport = offline(json_response({"data": []}), json_response({"data": []}))
    client.me().insights(params={"metric": "views"}).collect()
    client.post("7").insights(params={"metric": "views,likes"}).collect()
    assert [request.params for request in transport.requests] == [
        {"metric": "views"},
        {"metric": "views,likes"},
    ]


def test_insights_requests():
    client, transport = offline(
        json_response({"data": [{"name": "follower_demographics"}]}),
        json_response({"data": [{"name": "likes"}]}),
        json_response({"data": []}),
    )
    client.me().insights(metrics="follower_demographics", breakdown="country").collect()
    client.me().insights(since=date(2026, 11, 1), until=date(2026, 12, 1)).collect()
    client.post("7").insights(metrics=["likes", "views"]).collect()
    demographics, account, post = transport.requests
    assert demographics.url == f"{API}/me/threads_insights"
    assert demographics.params == {"metric": "follower_demographics", "breakdown": "country"}
    assert account.params == {
        "metric": ",".join(USER_METRICS),
        "since": "1793491200",
        "until": "1796083200",
    }
    assert post.url == f"{API}/7/insights"
    assert post.params == {"metric": "likes,views"}


def test_paginate_reads_the_lists_that_are_not_under_data():
    trends = {"trends": [{"title": "Solar eclipse 2026", "trend_id": "9876543210123456"}]}
    token_data = {"data": {"type": "USER", "is_valid": True}}
    client, _ = offline(json_response(trends), json_response(token_data))
    topics = client.paginate("trending_topics", params={"country_code": "US"}).collect()
    assert [topic["trend_id"] for topic in topics] == ["9876543210123456"]
    assert client.paginate("debug_token").collect() == [{"type": "USER", "is_valid": True}]


REFRESHED = {"access_token": "the-new-token", "token_type": "bearer", "expires_in": 5183944}


@pytest.mark.parametrize("asynchronous", [False, True])
def test_refresh_token(asynchronous, caplog):
    client, transport = offline(json_response(REFRESHED), json_response({"id": "1"}))
    with caplog.at_level(logging.DEBUG, logger="socialreaper"):
        if asynchronous:
            answer = asyncio.run(client.arefresh_token())
        else:
            answer = client.refresh_token()
    assert answer == REFRESHED
    refresh = transport.requests[0]
    assert refresh.url == "https://graph.threads.com/refresh_access_token"
    assert refresh.params == {"grant_type": "th_refresh_token", "access_token": "the-token"}
    assert "Authorization" not in refresh.headers
    assert "refresh_access_token" in caplog.text
    assert "the-token" not in caplog.text
    assert "the-new-token" not in caplog.text
    client.me().collect()
    assert transport.requests[1].headers["Authorization"] == "Bearer the-new-token"
    assert client._auth.secrets() == ("the-new-token", "the-token")


def test_a_token_that_can_no_longer_be_refreshed():
    client, transport = offline(
        json_response(EXPIRED, 400), json_response({"token_type": "bearer"})
    )
    with pytest.raises(AuthenticationError, match="Session has expired") as caught:
        client.refresh_token()
    assert "the-token" not in str(caught.value)
    assert "access_token" not in caught.value.request.params
    with pytest.raises(ResponseError, match="no access_token"):
        client.refresh_token()
    assert len(transport.requests) == 2


def test_from_env_reads_the_token():
    client = Threads.from_env(environ={"SOCIALREAPER_THREADS_ACCESS_TOKEN": "from-the-environment"})
    assert client._token.value == "from-the-environment"
    with pytest.raises(ConfigurationError, match="SOCIALREAPER_THREADS_ACCESS_TOKEN"):
        Threads.from_env(environ={})


def test_query_types():
    client = Threads("the-token")
    assert isinstance(client.me(), Users)
    assert isinstance(client.me().posts(), Posts)
    assert isinstance(client.me().replies(), Posts)
    assert isinstance(client.me().mentions().conversation(), Posts)
    assert isinstance(client.post("7").replies().replies(), Posts)
    assert isinstance(client.search("coffee"), Posts)
    assert isinstance(client.profile("meta"), Profiles)
    assert isinstance(client.profile("meta").posts(), Posts)
    assert isinstance(client.me().insights(), Query)
    assert isinstance(client.oembed(META_POST), Query)
