"""The request pipeline: credentials, pacing, retries and error mapping."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import gc
import http.server
import itertools
import json
import logging
import os
import pickle
import random
import threading
import traceback
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest

from socialreaper import (
    ApiError,
    AuthenticationError,
    BadRequestError,
    Bluesky,
    Client,
    ConfigurationError,
    Facebook,
    ForbiddenError,
    GitHub,
    HackerNews,
    NetworkError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    Request,
    ResponseError,
    Retry,
    ServerError,
    StackExchange,
    Threads,
    Tumblr,
    X,
    YouTube,
    credentials,
)
from socialreaper.auth import (
    Auth,
    BearerAuth,
    ClientCredentialsAuth,
    CookieAuth,
    HeaderAuth,
    QueryAuth,
)
from socialreaper.query import Page
from socialreaper.ratelimit import RateLimit, RateLimiter
from socialreaper.redact import without_userinfo
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.transport import AsyncHttpxTransport, HttpxTransport, TransportError

from .toy import Toy, ToyServer, toy


class Answer(http.server.BaseHTTPRequestHandler):
    """Answers with one item, or with a redirect from the server's ``redirects``.

    Connections are kept open between requests, as real APIs do. Each
    request's path and headers go in the server's ``seen``.
    """

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        location = self.server.redirects.get(self.path)
        if location:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"items": [{"id": "p0"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LocalServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen: list[tuple[str, dict[str, str]]] = []
        self.redirects: dict[str, str] = {}


@contextlib.contextmanager
def serve(
    handler: type[http.server.BaseHTTPRequestHandler], host: str = "127.0.0.1"
) -> Iterator[tuple[str, LocalServer]]:
    """Run an HTTP server on this machine. Yields its address and the server."""
    server = LocalServer((host, 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{server.server_address[1]}", server
    finally:
        server.shutdown()
        server.server_close()


def run(client: Client, mode: str, *paths: str) -> list:
    """Fetch each path in turn, synchronously or in one event loop, and close the client."""
    if mode == "sync":
        with client:
            return [client.fetch(path) for path in paths]

    async def scenario():
        async with client:
            return [await client.afetch(path) for path in paths]

    return asyncio.run(scenario())


def test_relative_urls_use_the_base_url_and_credentials_are_added(fetch):
    client, _, _ = toy()
    assert fetch(client, "posts")["items"][0]["id"] == "p0"
    sent = client._transport.requests[0]
    assert sent.url == "https://toy.test/api/posts"
    assert sent.headers["Authorization"] == "Bearer good-token"
    assert sent.headers["User-Agent"].startswith("socialreaper/")


def test_user_agent_can_be_set():
    client, _, _ = toy(user_agent="my-study/1.0")
    client.fetch("posts")
    assert client._transport.requests[0].headers["User-Agent"] == "my-study/1.0"


def test_absolute_urls_are_left_alone():
    client = Client(transport=MockTransport([json_response({"ok": True})]))
    assert client.fetch("https://elsewhere.test/x") == {"ok": True}
    assert client._transport.requests[0].url == "https://elsewhere.test/x"


@pytest.mark.parametrize("url", ["HTTPS://elsewhere.test/X", "Https://elsewhere.test/X"])
def test_the_scheme_of_a_url_can_be_in_capitals(url):
    clients = [Client(base_url="https://api.test"), Toy(), Bluesky(), Facebook("t"), GitHub()]
    clients += [HackerNews(), StackExchange(), Threads("t"), Tumblr("t"), X("t"), YouTube("t")]
    for client in clients:
        client._transport = MockTransport(lambda request: json_response({}))
        client.fetch(url)
        assert client._transport.requests[0].url == "https://elsewhere.test/X", client
    assert Request.get("a/HTTPS://b.test").url == "a/HTTPS://b.test"


def test_a_base_url_and_a_redirect_can_have_a_scheme_in_capitals():
    transport = redirecting("HTTPS://api.test/v1/next")
    auth = QueryAuth("api_key", "k")
    client = Client(auth, base_url="HTTPS://api.test/v1", transport=transport)
    client.fetch("start")
    assert [(request.url, dict(request.params)) for request in transport.requests] == [
        ("https://api.test/v1/start", {"api_key": "k"}),
        ("https://api.test/v1/next", {"api_key": "k"}),
    ]


def test_a_relative_url_without_a_base_url_is_a_configuration_error():
    client = Client(transport=MockTransport([]))
    with pytest.raises(ConfigurationError):
        client.fetch("posts")


def test_the_response_and_errors_hold_the_request_without_credentials():
    client = Client(
        QueryAuth("key", "s3cret-value"),
        base_url="https://api.test",
        transport=MockTransport([json_response({"error": {"message": "nope"}}, 400)]),
    )
    with pytest.raises(BadRequestError) as caught:
        client.fetch("things", params={"q": "cats"})
    assert client._transport.requests[0].params["key"] == "s3cret-value"
    assert "s3cret-value" not in str(caught.value)
    assert caught.value.request == Request.get("things", q="cats")
    assert caught.value.response.request == Request.get("things", q="cats")
    assert "nope" in str(caught.value)
    assert caught.value.status == 400


def test_a_response_says_whether_credentials_went_with_its_request():
    transport = MockTransport(lambda request: json_response({"error": {"message": "nope"}}, 400))
    client = Client(QueryAuth("key", "k"), base_url="https://api.test", transport=transport)
    for url, sent in [("things", True), ("https://other.test/things", False)]:
        with pytest.raises(BadRequestError) as caught:
            client.fetch(url)
        assert caught.value.response.credentials_sent is sent


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, BadRequestError),
        (401, AuthenticationError),
        (403, ForbiddenError),
        (404, NotFoundError),
        (410, NotFoundError),
        (422, BadRequestError),
    ],
)
def test_client_errors_are_raised_at_once(status, error):
    client, server, clock = toy()
    server.failures.append(status)
    with pytest.raises(error) as caught:
        client.fetch("posts")
    assert caught.value.status == status
    assert caught.value.platform == "toy"
    assert len(server.paths) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, BadRequestError),
        (401, AuthenticationError),
        (404, NotFoundError),
        (429, RateLimitError),
        (500, ServerError),
    ],
)
def test_a_failure_that_the_platforms_error_hook_lets_through_is_still_an_error(
    collect, status, error
):
    class Tolerant(Toy):
        def _error(self, response):
            if response.status == 404:
                return self._failure(response, message="no such list")
            return None

        def _page(self, response):
            return Page(response.json().get("items", []))

    answer = json_response({"error": {"message": f"failed with {status}"}}, status)
    client = Tolerant(transport=MockTransport([answer]), retry=lambda error, attempt: None)
    with pytest.raises(error) as caught:
        collect(client.paginate("posts"))
    message = "no such list" if status == 404 else f"failed with {status}"
    assert (caught.value.status, caught.value.message) == (status, message)


def test_paginate_uses_the_platforms_paging(collect):
    client, _, _ = toy(ToyServer(posts=5, page_size=2))
    assert len(collect(client.paginate("posts"))) == 5
    assert len(collect(client.paginate("posts", limit=3))) == 3


# -- query strings in URLs ---------------------------------------------------


def over_httpx(client_class, *args, mode="sync", **options):
    """A client whose requests go through the real transport to a local httpx handler.

    Returns the client and the URLs httpx was asked for, as it built them.
    The handler serves three pages of posts, ``cursor`` picking the page.
    """
    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        cursor = int(request.url.params.get("cursor", 0))
        body: dict = {"items": [{"id": f"p{cursor}"}]}
        if cursor < 2:
            body["next"] = cursor + 1
        return httpx.Response(200, json=body)

    mock = httpx.MockTransport(handle)
    if mode == "sync":
        transport = HttpxTransport(httpx.Client(transport=mock))
    else:
        transport = AsyncHttpxTransport(httpx.AsyncClient(transport=mock))
    client = client_class(*args, transport=transport, **options)
    instant(client)
    return client, sent


def test_a_request_moves_the_query_string_of_its_url_into_its_params():
    request = Request("GET", "posts?tag=a&since=2026-01-01&tag=b&empty=#top", {"since": "2027"})
    assert request.url == "posts"
    assert request.params == {"tag": ["a", "b"], "since": "2027", "empty": ""}
    assert list(request.params) == ["tag", "since", "empty"]
    assert request.describe() == "GET posts?tag=a&tag=b&since=2027&empty="
    assert Request.from_dict(request.to_dict()) == request
    # A checkpoint written before the query string was moved reads the same way.
    assert Request.from_dict(
        {"method": "GET", "url": "posts?tag=a", "params": {"cursor": "2"}}
    ) == (Request.get("posts", tag="a", cursor="2"))
    assert Request.get("https://api.test/a#part").url == "https://api.test/a"
    assert Request.from_url("https://api.test/a?key=k&b=1", drop=["key"]) == Request.get(
        "https://api.test/a", b="1"
    )


def test_a_query_string_in_a_path_survives_the_parameters_added_to_it():
    client, sent = over_httpx(Toy)
    items = client.paginate("posts?tag=python&tag=go&since=2026-01-01").collect()
    assert [item["id"] for item in items] == ["p0", "p1", "p2"]
    assert sent == [
        "https://toy.test/api/posts?tag=python&tag=go&since=2026-01-01",
        "https://toy.test/api/posts?tag=python&tag=go&since=2026-01-01&cursor=1",
        "https://toy.test/api/posts?tag=python&tag=go&since=2026-01-01&cursor=2",
    ]

    client, sent = over_httpx(Toy)
    client.fetch("https://toy.test/api/posts?tag=python&n=1", params={"n": 2, "q": "x"})
    assert sent == ["https://toy.test/api/posts?tag=python&n=2&q=x"]


def test_a_query_string_in_a_path_survives_a_key_sent_as_a_parameter(mode):
    client, sent = over_httpx(
        Client, QueryAuth("key", "s3cret-key"), base_url="https://api.test", mode=mode
    )
    if mode == "sync":
        client.fetch("things?q=cats&sort=new")
    else:
        asyncio.run(client.afetch("things?q=cats&sort=new"))
    assert sent == ["https://api.test/things?q=cats&sort=new&key=s3cret-key"]


def test_a_credential_inside_a_url_is_hidden_from_errors_and_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="socialreaper")
    client, server, _ = toy(ToyServer(posts=5, page_size=2))

    def second_page_fails(request):
        if request.params.get("cursor"):
            return json_response({"error": {"message": "boom"}}, 400)
        return server(request)

    client._transport._handler = second_page_fails
    query = client.paginate("https://toy.test/api/posts?access_token=s3cret-token&after=abc")
    with pytest.raises(BadRequestError) as caught:
        query.collect()
    assert "s3cret-token" not in str(caught.value)
    assert "posts?access_token=REDACTED&after=abc&cursor=2" in str(caught.value)
    assert "s3cret-token" not in caplog.text


@pytest.mark.parametrize("password", ["pa55word", "p'a55word", "p'a\"55word"])
def test_a_password_in_a_url_is_hidden_from_errors_and_logs(caplog, password):
    caplog.set_level(logging.INFO, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="socialreaper")

    class Refuse(Answer):
        def do_GET(self):
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

    client = Client(retry=Retry(attempts=0))
    with serve(Refuse) as (address, _), client, pytest.raises(BadRequestError) as caught:
        client.fetch(address.replace("http://", f"http://user:{password}@") + "/x?q=1")
    shown = address.replace("http://", "http://REDACTED@")
    assert str(caught.value).endswith(f"[GET {shown}/x?q=1]")
    loggers = {record.name for record in caplog.records if shown in record.getMessage()}
    assert loggers == {"socialreaper", "httpx"}
    assert "55word" not in str(caught.value) + caplog.text


def test_only_the_part_of_a_url_before_the_host_is_hidden_as_a_password():
    for url, shown in [
        ("https://user:p@ss@social.test/@user", "https://REDACTED@social.test/@user"),
        ("https://social.test/@user/1?by=a@b.test", "https://social.test/@user/1?by=a%40b.test"),
    ]:
        assert Request.get(url).describe() == f"GET {shown}"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("https://us:pa'ss@host/x", "https://REDACTED@host/x"),
        ("https://us:pa's\"s@host/x", "https://REDACTED@host/x"),
        ("'https://us:pa'ss@host/x'", "'https://REDACTED@host/x'"),
        (repr("https://us:pa's\"s@host/x"), "'https://REDACTED@host/x'"),
        (json.dumps(["https://us:pa's\"s@host/x"]), '["https://REDACTED@host/x"]'),
        (
            "'https://a.test' or 'https://us:pw@b.test'",
            "'https://a.test' or 'https://REDACTED@b.test'",
        ),
        ("'https://us:pw@a.test','me@b.test'", "'https://REDACTED@a.test','me@b.test'"),
        ('{"url":"https://a.test","by":"me@b.test"}', '{"url":"https://a.test","by":"me@b.test"}'),
        (
            'GET https://a.test "HTTP/1.1 200 OK" me@b.test',
            'GET https://a.test "HTTP/1.1 200 OK" me@b.test',
        ),
    ],
)
def test_a_password_can_have_a_quote_and_a_quoted_url_ends_at_its_own(text, shown):
    assert without_userinfo(text) == shown


def test_the_repr_of_a_request_hides_credentials_and_nothing_else():
    request = Request(
        "post",
        "https://user:pa55word@social.test/x?Access_Token=s3cret",
        {"key": ["s3cret", "s3cret"], "page_token": "abc"},
        {"authorization": "Bearer s3cret", "X-Foo-Api-Key": "s3cret", "Accept": "text/html"},
        json={
            "Password": "s3cret",
            "auth": [{"token": {"value": "s3cret"}, "id": 1}],
            "password": None,
            "secret": True,
            1: "a",
        },
        data={"client_secret": "s3cret", "refresh_token": ["s3cret"], "q": "cats"},
    )
    assert repr(request) == (
        "Request(method='POST', url='https://REDACTED@social.test/x', "
        "params={'Access_Token': 'REDACTED', 'key': 'REDACTED', 'page_token': 'abc'}, "
        "headers={'authorization': 'REDACTED', 'X-Foo-Api-Key': 'REDACTED', "
        "'Accept': 'text/html'}, "
        "json={'Password': 'REDACTED', 'auth': [{'token': 'REDACTED', 'id': 1}], "
        "'password': None, 'secret': True, 1: 'a'}, "
        "data={'client_secret': 'REDACTED', 'refresh_token': 'REDACTED', 'q': 'cats'})"
    )


# -- retries ---------------------------------------------------------------


def test_network_failures_are_retried_with_backoff(fetch):
    client, server, clock = toy()
    server.failures.extend([TransportError("connection reset"), TransportError("timed out")])
    assert fetch(client, "posts")["items"]
    assert clock.sleeps == [1.0, 2.0]
    assert len(server.paths) == 3


def test_network_failures_give_up_after_the_retries():
    client, server, clock = toy(retry=Retry(attempts=2))
    server.failures.extend([TransportError("down")] * 3)
    with pytest.raises(NetworkError) as caught:
        client.fetch("posts")
    assert isinstance(caught.value.__cause__, TransportError)
    assert caught.value.status is None
    assert clock.sleeps == [1.0, 2.0]


def test_failures_that_cannot_succeed_are_not_retried():
    client, server, clock = toy()
    server.failures.append(TransportError("bad URL", retryable=False))
    with pytest.raises(NetworkError):
        client.fetch("posts")
    assert clock.sleeps == []


def test_server_errors_are_retried(fetch):
    client, server, clock = toy()
    server.failures.extend([500, 502, 503])
    assert fetch(client, "posts")["items"]
    assert clock.sleeps == [1.0, 2.0, 4.0]


def test_server_errors_give_up_after_the_retries():
    client, server, _ = toy(retry=Retry(attempts=1))
    server.failures.extend([500, 500])
    with pytest.raises(ServerError):
        client.fetch("posts")
    assert len(server.paths) == 2


def test_a_server_error_honours_retry_after():
    client, server, clock = toy()
    server.failures.append((503, {"Retry-After": "7"}))
    client.fetch("posts")
    assert clock.sleeps == [7.0]


def test_a_retry_function_does_not_cut_a_servers_retry_after_short():
    client, server, clock = toy(retry=lambda error, attempt: 1.0 if attempt <= 3 else None)
    server.failures.append((503, {"Retry-After": "7"}))
    client.fetch("posts")
    assert clock.sleeps == [7.0]


def test_a_server_error_asking_for_a_wait_longer_than_max_wait_raises():
    client, server, clock = toy(max_wait=60)
    server.failures.append((503, {"Retry-After": "86400"}))
    with pytest.raises(ServerError) as caught:
        client.fetch("posts")
    assert caught.value.retry_after == 86400
    assert clock.sleeps == []
    assert len(server.paths) == 1


def test_backoff_has_jitter_and_a_ceiling(monkeypatch):
    error = ServerError("down")
    monkeypatch.setattr(random, "random", lambda: 0.0)
    assert Retry()(error, 1) == 0.5
    assert Retry()(error, 3) == 2.0
    monkeypatch.setattr(random, "random", lambda: 1.0)
    assert Retry(attempts=30)(error, 20) == 60.0
    assert Retry(jitter=False, backoff=3, factor=1)(error, 4) == 3.0
    assert Retry()(error, 5) is None


def test_retry_policy_can_be_any_function(fetch):
    asked = []

    def patient(error, attempt):
        asked.append((type(error).__name__, attempt))
        return 30.0 * attempt if attempt <= 3 else None

    client, server, clock = toy(retry=patient)
    server.failures.extend([TransportError("reset"), 500, 404])
    assert fetch(client, "posts")["items"]
    assert asked == [("NetworkError", 1), ("ServerError", 2), ("NotFoundError", 3)]
    assert clock.sleeps == [30.0, 60.0, 90.0]


def test_the_retry_function_in_the_docs_still_waits_out_throttles():
    usual = Retry()

    def patient(error, attempt):
        if isinstance(error, (NetworkError, ServerError)):
            return 30 * attempt if attempt <= 10 else None
        return usual(error, attempt)

    client, server, clock = toy(retry=patient)
    server.failures.extend([TransportError("reset"), (429, {"Retry-After": "2"}), 500])
    assert client.fetch("posts")["items"]
    assert clock.sleeps == [30.0, 2.0, 60.0]


def test_stats_count_requests_retries_and_waits():
    seen = []

    def patient(error, attempt):
        seen.append((client.stats.requests, client.stats.waiting))
        return 30.0

    client, server, _ = toy(retry=patient)
    server.failures.extend([TransportError("reset"), 500, (429, {"Retry-After": "2"})])
    client.fetch("posts")
    assert seen == [(1, None), (2, None), (3, None)]
    assert (client.stats.requests, client.stats.retries) == (4, 3)
    assert client.stats.waited == 90.0
    assert client.stats.waiting is None


def test_retry_can_cover_more_errors_or_none():
    client, server, clock = toy(retry=Retry(on=(ServerError, BadRequestError), jitter=False))
    server.failures.append(400)
    client.fetch("posts")
    assert clock.sleeps == [1.0]

    client, server, clock = toy(retry=Retry(attempts=0))
    server.failures.append(500)
    with pytest.raises(ServerError):
        client.fetch("posts")
    assert clock.sleeps == []


# -- rate limits -----------------------------------------------------------


def test_a_throttled_request_waits_for_retry_after(fetch):
    client, server, clock = toy()
    server.failures.append((429, {"Retry-After": "30"}))
    assert fetch(client, "posts")["items"]
    assert clock.sleeps == [30.0]


def test_each_wait_for_a_rate_limit_is_logged_once(fetch, caplog):
    caplog.set_level(logging.INFO, logger="socialreaper")
    client, server, clock = toy()
    reset = {"x-remaining": "0", "x-reset": str(client._time() + 60)}
    server.failures += [(429, {"Retry-After": "6"}), (429, {"Retry-After": "2"}), (429, reset)]
    fetch(client, "posts")
    # A window that a response closes without a throttle has its own line.
    client._limiter.block(90.0, client._clock())
    fetch(client, "posts")
    assert caplog.messages == [
        "toy: throttled; waiting 6s",
        "toy: throttled; waiting 2s",
        # The API gave a longer wait in its headers than the client's own.
        "toy: throttled; waiting 52s",
        "toy: waiting 90s for the rate limit",
    ]
    assert clock.sleeps == [6.0, 2.0, 52.0, 90.0]


def test_a_throttle_that_ends_the_run_is_not_logged_as_a_wait(caplog):
    caplog.set_level(logging.INFO, logger="socialreaper")
    client, server, _ = toy(max_wait=30)
    server.failures.append((429, {"x-remaining": "0", "x-reset": str(client._time() + 60)}))
    with pytest.raises(RateLimitError, match="longer than the max wait of 30 seconds"):
        client.fetch("posts")
    assert caplog.messages == []


def test_retry_after_as_a_date():
    client, server, clock = toy()
    clock.now = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC
    server.failures.append((429, {"Retry-After": "Tue, 14 Nov 2023 22:14:20 GMT"}))
    client.fetch("posts")
    assert clock.sleeps == [60.0]


@pytest.mark.parametrize(
    ("value", "wait"),
    [
        # A date in "-0000" has no time zone, and counts as UTC.
        ("Tue, 14 Nov 2023 22:14:20 -0000", 60.0),
        ("Tue, 14 Nov 2023 23:14:20 +0100", 60.0),
        # One that has passed is no wait.
        ("Tue, 14 Nov 2023 22:00:00 GMT", 0.0),
        ("-5", 0.0),
        ("soon", None),
        ("", None),
    ],
)
def test_the_forms_that_retry_after_can_take(value, wait):
    client, _, clock = toy()
    clock.now = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC
    response = json_response({}, 429, {"Retry-After": value})
    assert client._retry_after(response) == wait


@pytest.mark.parametrize(
    ("moment", "wait"),
    [
        ("2023-11-14T22:14:20Z", 60.0),
        ("2023-11-14T23:14:20+01:00", 60.0),
        ("2023-11-14T22:14:20", 60.0),
        (datetime(2023, 11, 14, 22, 14, 20), 60.0),
        (datetime(2023, 11, 14, 22, 14, 20, tzinfo=UTC), 60.0),
        ("1700000060", 60.0),
        (1_700_000_060, 60.0),
        ("2023-11-14T22:00:00Z", 0.0),
        (1_600_000_000, 0.0),
        ("tomorrow", None),
        ("", None),
        (None, None),
    ],
)
def test_the_forms_that_a_reset_time_can_take(moment, wait):
    client, _, clock = toy()
    clock.now = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC
    assert client._until(moment) == wait


def test_a_wait_longer_than_max_wait_raises():
    client, server, clock = toy(max_wait=60)
    server.failures.append((429, {"Retry-After": "3600"}))
    with pytest.raises(RateLimitError) as caught:
        client.fetch("posts")
    assert caught.value.retry_after == 3600
    assert clock.sleeps == []
    # The limiter remembers, so the next call fails fast without a request.
    with pytest.raises(RateLimitError):
        client.fetch("posts")
    assert len(server.paths) == 1


def test_a_throttle_that_is_not_retried_still_holds_back_the_next_request():
    client, server, clock = toy(retry=Retry(throttles=0), max_wait=0)
    server.failures.append((429, {"Retry-After": "30"}))
    with pytest.raises(RateLimitError):
        client.fetch("posts")
    with pytest.raises(RateLimitError) as caught:
        client.fetch("posts")
    assert caught.value.retry_after == 30
    assert len(server.paths) == 1

    client, server, clock = toy(retry=Retry(throttles=0))
    server.failures.append((429, {"Retry-After": "30"}))
    with pytest.raises(RateLimitError):
        client.fetch("posts")
    assert client.fetch("posts")["items"]
    assert clock.sleeps == [30.0]
    assert len(server.paths) == 2


def test_max_wait_none_waits_as_long_as_it_takes():
    client, server, clock = toy(max_wait=None)
    server.failures.append((429, {"Retry-After": "86400"}))
    client.fetch("posts")
    assert clock.sleeps == [86400.0]


def test_throttling_without_retry_after_backs_off():
    client, server, clock = toy()
    server.failures.extend([429, 429])
    client.fetch("posts")
    assert clock.sleeps == [5.0, 10.0]


def test_a_throttle_that_asks_for_no_wait_backs_off_from_the_second_time():
    client, server, clock = toy()
    server.failures.extend([(429, {"Retry-After": "0"})] * 3)
    client.fetch("posts")
    assert clock.sleeps == [10.0, 20.0]

    client, server, clock = toy()
    server.failures.extend([(429, {"Retry-After": "0.5"})] * 5)
    with pytest.raises(RateLimitError):
        client.fetch("posts")
    assert clock.sleeps == [0.5, 10.0, 20.0, 40.0]
    assert len(server.paths) == 5


def test_a_throttle_that_asks_for_a_second_backs_off_from_the_second_time():
    # Platforms round a wait that has already passed up to a second.
    client, server, clock = toy()
    server.failures.extend([(429, {"Retry-After": "1"})] * 5)
    with pytest.raises(RateLimitError):
        client.fetch("posts")
    assert clock.sleeps == [1.0, 10.0, 20.0, 40.0]


def test_endless_throttling_gives_up():
    client, server, _ = toy(retry=Retry(throttles=2))
    server.failures.extend([429] * 5)
    with pytest.raises(RateLimitError):
        client.fetch("posts")
    assert len(server.paths) == 3


def test_an_exhausted_window_in_the_headers_delays_the_next_request():
    client, server, clock = toy()
    reset = clock.now + 45
    server.failures.append((200, {"X-Remaining": "0", "X-Reset": str(reset)}))
    client.fetch("posts")
    assert clock.sleeps == []
    client.fetch("posts")
    assert clock.sleeps == [45.0]


def test_min_interval_spaces_requests(collect):
    client, _, clock = toy(ToyServer(posts=6, page_size=2), min_interval=2.0)
    collect(client.posts())
    assert clock.sleeps == [2.0, 2.0]


def test_max_wait_does_not_count_the_spacing_between_requests(collect):
    client, _, clock = toy(ToyServer(posts=6, page_size=2), min_interval=2.0, max_wait=0)
    assert len(collect(client.posts())) == 6
    assert clock.sleeps == [2.0, 2.0]


def test_max_wait_zero_still_refuses_a_window_the_api_closed():
    client, server, clock = toy(min_interval=2.0, max_wait=0)
    server.failures.append((200, {"X-Remaining": "0", "X-Reset": str(clock.now + 45)}))
    client.fetch("posts")
    with pytest.raises(RateLimitError) as caught:
        client.fetch("posts")
    assert caught.value.retry_after == 45
    assert clock.sleeps == []


def test_a_request_waiting_its_turn_heeds_a_window_closed_meanwhile():
    class Slow(MockTransport):
        async def asend(self, request):
            # The other request starts waiting for its turn before this answer comes.
            await asyncio.sleep(0)
            return await super().asend(request)

    async def scenario(max_wait):
        def answer(request):
            first = len(transport.requests) == 1
            headers = {"X-Remaining": "0", "X-Reset": str(clock.now + 60)} if first else {}
            return json_response({"items": []}, headers=headers)

        transport = Slow(answer)
        client = Toy(transport=transport, min_interval=0.05, max_wait=max_wait)
        clock = instant(client)
        results = await asyncio.gather(
            client.afetch("posts"), client.afetch("posts"), return_exceptions=True
        )
        return results, len(transport.requests), clock.sleeps

    results, sent, sleeps = asyncio.run(scenario(max_wait=0))
    assert results[0] == {"items": []}
    assert isinstance(results[1], RateLimitError)
    assert results[1].retry_after == pytest.approx(60.0)
    assert sent == 1
    assert sleeps == pytest.approx([0.05])

    results, sent, sleeps = asyncio.run(scenario(max_wait=None))
    assert results == [{"items": []}, {"items": []}]
    assert sent == 2
    assert sleeps == pytest.approx([0.05, 60.0])


def test_a_bucket_can_have_its_own_interval_that_concurrent_requests_share():
    limiter = RateLimiter()
    limiter.space("search", 0.5)
    assert [limiter.acquire(100.0, "search") for _ in range(3)] == [0.0, 0.5, 1.0]
    # Other buckets are not held back by it.
    assert limiter.acquire(100.0) == 0.0
    assert limiter.acquire(100.0, "other") == 0.0
    # Spacing is not a wait the API asked for.
    assert limiter.blocked(100.0, "search") == 0.0
    limiter.block(30.0, 100.0, "search")
    assert limiter.blocked(100.0, "search") == 30.0
    assert limiter.blocked(100.0, "other") == 0.0


def test_a_wait_for_one_bucket_does_not_hold_back_the_others():
    limiter = RateLimiter(0.04)
    limiter.block(600.0, 1.0, "comments")
    assert limiter.acquire(1.0, "comments") == pytest.approx(600.0)
    assert limiter.delay(1.0, "answers") == 0.0
    assert limiter.blocked(1.0, "answers") == 0.0
    # The spacing is kept from every start handed out, near or far.
    assert limiter.acquire(1.0, "answers") == 0.0
    assert limiter.delay(1.0, "answers") == pytest.approx(0.04)
    # Requests that wait out the same block keep their spacing among themselves.
    assert limiter.acquire(1.0, "comments") == pytest.approx(600.04)
    # A block on every bucket holds back every bucket.
    limiter.block(30.0, 1.0)
    assert limiter.acquire(1.0, "answers") == pytest.approx(30.0)
    assert limiter.acquire(1.0, "posts") == pytest.approx(30.04)


def test_min_interval_holds_between_any_two_requests_whatever_their_buckets():
    limiter = RateLimiter(1.0)
    limiter.block(10.0, 0.0, "search")
    starts = [limiter.acquire(0.0, "search")] + [limiter.acquire(0.0, "core") for _ in range(12)]
    # The other bucket goes on during the block, and makes room for the
    # waiting request when it is due.
    assert starts == [10.0, 0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 11.0, 12.0]


def test_min_interval_and_bucket_intervals_hold_in_any_mix_of_requests():
    rng = random.Random(7)  # noqa: S311 - not for security
    limiter = RateLimiter(0.5)
    limiter.space("search", 2.0)
    starts: dict[str, list[float]] = {}
    now = 0.0
    for _ in range(2000):
        now += rng.choice([0.0, 0.0, 0.1, 0.7, 3.0])
        bucket = rng.choice(["", "core", "search", "graphql"])
        if rng.random() < 0.05:
            limiter.block(rng.uniform(0.0, 30.0), now, bucket)
            continue
        due = now + limiter.blocked(now, bucket)
        start = now + limiter.acquire(now, bucket)
        assert start >= due
        starts.setdefault(bucket, []).append(start)
    every = sorted(start for found in starts.values() for start in found)
    assert min(b - a for a, b in itertools.pairwise(every)) >= 0.5 - 1e-9
    search = sorted(starts["search"])
    assert min(b - a for a, b in itertools.pairwise(search)) >= 2.0 - 1e-9


def test_concurrent_queries_in_other_buckets_go_on_while_one_bucket_waits():
    class Bucketed(Toy):
        def _bucket(self, request):
            return "comments" if "comments" in request.url else "posts"

    waits: dict[str, list[float]] = {"comments": [], "posts": []}

    async def scenario(max_wait):
        client = Bucketed(transport=MockTransport(ToyServer()), min_interval=0.04)
        client.max_wait = max_wait
        parked = asyncio.Event()

        async def asleep(seconds):
            name = asyncio.current_task().get_name()
            waits[name].append(seconds)
            if name == "comments" and seconds > 60:
                await parked.wait()
            await asyncio.sleep(0)

        client._clock = lambda: 1000.0
        client._asleep = asleep
        client._limiter.block(600.0, 1000.0, "comments")
        comments = asyncio.create_task(client.afetch("posts/p0/comments"), name="comments")
        await asyncio.sleep(0)
        posts = await asyncio.create_task(client.posts().acollect(), name="posts")
        comments.cancel()
        with contextlib.suppress(asyncio.CancelledError, RateLimitError):
            await comments
        return posts

    assert len(asyncio.run(scenario(max_wait=None))) == 5
    assert waits["comments"] == [600.0]
    assert max(waits["posts"]) < 1

    # max_wait counts the wait for the bucket's own block.
    waits = {"comments": [], "posts": []}
    assert len(asyncio.run(scenario(max_wait=60))) == 5
    assert waits["comments"] == []
    assert max(waits["posts"]) < 1


def test_a_request_sent_elsewhere_the_second_time_counts_against_the_limit_there(fetch):
    class Moving(Client):
        base_url = "https://a.test"
        host = "https://a.test"

        def _prepare(self, request):
            return request.replace(url=f"{self.host}/{request.url}")

        def _bucket(self, request):
            return self._prepare(request).url.split("/")[2]

        def _recover(self, error):
            self.host = "https://b.test"
            return isinstance(error, AuthenticationError)

    answers = [json_response({}, 401), json_response({}, 429, {"Retry-After": "40"})]
    client = Moving(transport=MockTransport([*answers, json_response({"ok": True})]))
    clock = instant(client)
    client._limiter.space("b.test", 5.0)
    assert fetch(client, "x") == {"ok": True}
    urls = [request.url for request in client._transport.requests]
    assert urls == ["https://a.test/x", "https://b.test/x", "https://b.test/x"]
    assert clock.sleeps == [40.0]
    assert client._limiter.blocked(0.0, "a.test") == 0.0
    assert client._limiter.blocked(0.0, "b.test") > 0.0
    # The spacing of the second host's requests counts too.
    assert client._limiter.delay(client._clock(), "b.test") == 5.0


def test_quota_errors_are_not_waited_out():
    class Metered(Toy):
        def _error(self, response):
            if response.status == 429:
                return self._failure(response, QuotaExceededError, message="daily quota used up")
            return super()._error(response)

    client = Metered(transport=MockTransport(ToyServer()))
    clock = instant(client)
    client._transport._handler.failures.append((429, {"Retry-After": "5"}))
    with pytest.raises(QuotaExceededError):
        client.fetch("posts")
    assert clock.sleeps == []


def test_a_platform_can_hold_requests_back_without_counting_them():
    class Paused(Toy):
        def _rate_limit(self, response):
            return RateLimit(pause=10.0)

    client = Paused(transport=MockTransport(ToyServer()))
    clock = instant(client)
    client.fetch("posts")
    assert client.stats.remaining is None
    client.fetch("posts")
    assert clock.sleeps == [10.0]


@pytest.mark.parametrize("limit", [{"remaining": 0, "reset_after": 60}, {"pause": 60}])
@pytest.mark.parametrize(
    ("named", "waits"),
    [
        ({}, {"search": 60.0, "core": 0.0}),
        ({"bucket": "core"}, {"search": 0.0, "core": 60.0}),
        ({"bucket": ""}, {"search": 60.0, "core": 60.0}),
    ],
)
def test_a_rate_limit_holds_back_its_requests_bucket_unless_it_names_another(limit, named, waits):
    class Bucketed(Toy):
        def _bucket(self, request):
            return "search" if "search" in request.url else "core"

        def _rate_limit(self, response):
            return RateLimit(**limit, **named)

    client = Bucketed(transport=MockTransport([json_response({})]))
    instant(client)
    client.fetch("search")
    now = client._clock()
    assert {name: client._limiter.blocked(now, name) for name in waits} == waits


def test_rate_limits_can_be_tracked_per_bucket():
    class Bucketed(Toy):
        def _bucket(self, request):
            return "search" if "search" in request.url else ""

    server = ToyServer()
    client = Bucketed(transport=MockTransport(server), max_wait=10)
    instant(client)
    client._limiter.block(3600, client._clock(), "search")
    assert client.fetch("posts")["items"]
    with pytest.raises(RateLimitError):
        client.fetch("search")


# -- credentials -------------------------------------------------------------


def token_server(lifetime: int = 3600, reject_first_token: bool = False):
    state = {"issued": 0, "calls": []}

    def handle(request: Request):
        state["calls"].append(request)
        if request.url == "https://id.test/token":
            if request.data["client_secret"] != "the-secret":
                return json_response({"error": "invalid_client", "message": "bad secret"}, 400)
            state["issued"] += 1
            return json_response(
                {"access_token": f"token-{state['issued']}", "expires_in": lifetime}
            )
        token = request.headers.get("Authorization", "")
        if reject_first_token and token == "Bearer token-1":
            return json_response({"error": {"message": "expired"}}, 401)
        if not token.startswith("Bearer token-"):
            return json_response({"error": {"message": "no token"}}, 401)
        return json_response({"token": token, "client": request.headers.get("Client-Id")})

    return handle, state


def credentialed(handle, secret: str = "the-secret") -> Client:
    auth = ClientCredentialsAuth(
        "https://id.test/token", "the-id", secret, headers={"Client-Id": "the-id"}
    )
    client = Client(auth, base_url="https://api.test", transport=MockTransport(handle))
    instant(client)
    return client


def test_client_credentials_fetches_a_token_once(fetch):
    handle, state = token_server()
    client = credentialed(handle)
    assert fetch(client, "a") == {"token": "Bearer token-1", "client": "the-id"}
    assert fetch(client, "b")["token"] == "Bearer token-1"
    assert state["issued"] == 1
    assert state["calls"][0].data == {
        "grant_type": "client_credentials",
        "client_id": "the-id",
        "client_secret": "the-secret",
    }


def test_client_credentials_renews_before_expiry():
    handle, _ = token_server(lifetime=3600)
    client = credentialed(handle)
    client.fetch("a")
    client._sleep(3600 - 30)
    assert client.fetch("b")["token"] == "Bearer token-2"


def test_a_rejected_token_is_replaced_once():
    handle, state = token_server(reject_first_token=True)
    client = credentialed(handle)
    assert client.fetch("a")["token"] == "Bearer token-2"
    assert state["issued"] == 2


def test_a_replaced_token_is_still_a_secret():
    handle, _ = token_server(reject_first_token=True)
    client = credentialed(handle)
    client.fetch("a")
    assert client._auth.secrets() == ("the-id", "the-secret", "token-2", "token-1")


@pytest.mark.parametrize("url", ["https://other.test/secret", "public", "moved"])
def test_a_refusal_of_a_request_sent_without_credentials_keeps_them(url):
    handle, state = token_server()

    class SomeRequests(ClientCredentialsAuth):
        def needs(self, request):
            return not request.url.endswith("/public")

    def answer(request: Request):
        if request.url == "https://api.test/moved":
            return json_response(None, 302, {"Location": "https://other.test/landed"})
        return handle(request)

    auth = SomeRequests("https://id.test/token", "the-id", "the-secret")
    client = Client(auth, base_url="https://api.test", transport=MockTransport(answer))
    instant(client)
    client.fetch("a")
    before = len(client._transport.requests)
    with pytest.raises(AuthenticationError):
        client.fetch(url)
    sent = [request.url for request in client._transport.requests[before:]]
    assert len(sent) == len(set(sent))
    assert client.fetch("b")["token"] == "Bearer token-1"
    assert state["issued"] == 1


def test_fixed_credentials_are_not_retried_when_rejected():
    client, server, _ = toy(token="wrong")
    with pytest.raises(AuthenticationError):
        client.fetch("posts")
    assert len(server.paths) == 1


def test_a_refused_token_request_is_an_authentication_error_without_the_secret():
    handle, state = token_server()
    client = credentialed(handle, secret="wrong-secret")
    with pytest.raises(AuthenticationError) as caught:
        client.fetch("a")
    assert "bad secret" in str(caught.value)
    assert "wrong-secret" not in str(caught.value)
    assert caught.value.request.data is None
    assert len(state["calls"]) == 1


def failing_token_server(*failures: tuple[int, dict[str, str]]):
    """A token endpoint that answers with ``failures`` first, then issues tokens."""
    handle, state = token_server()
    queue = list(failures)

    def answer(request: Request):
        if request.url == "https://id.test/token" and queue:
            state["calls"].append(request)
            status, headers = queue.pop(0)
            return json_response({"message": "try later"}, status, headers)
        return handle(request)

    return answer, state


@pytest.mark.parametrize(
    ("status", "headers", "sleeps"),
    [
        (503, {}, [1.0]),
        (500, {"Retry-After": "3"}, [3.0]),
        (408, {}, [1.0]),
        (429, {"Retry-After": "2"}, [2.0]),
        (429, {}, [5.0]),
    ],
)
def test_a_token_endpoint_that_is_down_or_busy_is_retried(status, headers, sleeps):
    handle, state = failing_token_server((status, headers))
    client = credentialed(handle)
    assert client.fetch("a")["token"] == "Bearer token-1"
    assert client._sleep.__self__.sleeps == sleeps
    assert [call.url for call in state["calls"]] == ["https://id.test/token"] * 2 + [
        "https://api.test/a"
    ]


def test_a_token_endpoint_that_stays_down_is_a_server_error_without_the_secret():
    handle, state = failing_token_server((503, {}), (503, {}))
    client = credentialed(handle)
    client.retry = Retry(attempts=1, jitter=False)
    with pytest.raises(ServerError) as caught:
        client.fetch("a")
    assert caught.value.status == 503
    assert "the-secret" not in str(caught.value)
    assert caught.value.request.data is None
    assert len(state["calls"]) == 2


def test_a_token_endpoint_throttling_past_max_wait_raises():
    handle, _ = failing_token_server((429, {"Retry-After": "3600"}))
    client = credentialed(handle)
    client.max_wait = 60
    with pytest.raises(RateLimitError) as caught:
        client.fetch("a")
    assert caught.value.retry_after == 3600
    assert client._sleep.__self__.sleeps == []


def test_client_credentials_with_basic_auth_and_scope():
    seen = []

    def handle(request: Request):
        seen.append(request)
        return json_response({"access_token": "t"})

    auth = ClientCredentialsAuth("https://id.test/token", "id", "secret", basic=True, scope="read")
    client = Client(auth, base_url="https://api.test", transport=MockTransport(handle))
    client.fetch("a")
    assert seen[0].headers["Authorization"] == "Basic aWQ6c2VjcmV0"
    assert seen[0].data == {"grant_type": "client_credentials", "scope": "read"}
    assert seen[1].headers["Authorization"] == "Bearer t"


def test_header_auth():
    transport = MockTransport([json_response({})])
    client = Client(HeaderAuth("X-Api-Key", "k"), base_url="https://api.test", transport=transport)
    client.fetch("a")
    assert transport.requests[0].headers["X-Api-Key"] == "k"


def test_credentials_lose_the_whitespace_around_them():
    assert HeaderAuth("X-Api-Key", " k3y-value\n").value == "k3y-value"
    assert BearerAuth("t0ken-value\r\n").apply(Request.get("a")).headers == {
        "Authorization": "Bearer t0ken-value"
    }
    assert QueryAuth("key", "\tk3y-value ").value == "k3y-value"
    auth = ClientCredentialsAuth(
        "https://id.test/token", " the-id\n", "the-secret\n", headers={"Client-Id": "the-id\n"}
    )
    assert (auth.client_id, auth.client_secret) == ("the-id", "the-secret")
    assert auth.headers == {"Client-Id": "the-id"}
    client = Toy.from_env(environ={"SOCIALREAPER_TOY_TOKEN": "from-a-file\n"})
    assert client._auth.value == "from-a-file"


def test_a_credential_with_a_line_break_inside_is_refused_without_showing_it():
    for build in (
        lambda: BearerAuth("s3cret\nmore"),
        lambda: HeaderAuth("X-Api-Key", "s3cret\x00more"),
        lambda: QueryAuth("key", "s3cret\rmore"),
        lambda: ClientCredentialsAuth("https://id.test/token", "id", "s3cret\nmore"),
    ):
        with pytest.raises(ConfigurationError) as caught:
            build()
        assert "s3cret" not in str(caught.value)


def test_a_header_credential_outside_ascii_is_refused_without_showing_it():
    for build in (
        lambda: BearerAuth("s3cret…"),
        lambda: HeaderAuth("X-Api-Key", "s3cret-é"),
        lambda: ClientCredentialsAuth(
            "https://id.test/token", "id", "x", headers={"Id": "s3cret…"}
        ),
        lambda: Toy(token="s3cret…token"),
    ):
        with pytest.raises(ConfigurationError, match="outside ASCII") as caught:
            build()
        assert "s3cret" not in str(caught.value)
    # A key in the query string is sent percent-encoded, and the API judges it.
    assert QueryAuth("key", "s3cret-é").value == "s3cret-é"


def test_a_header_outside_ascii_is_a_network_error_that_is_not_retried_or_shown(mode):
    class Unchecked(Auth):
        """Like a platform's own auth that adds a value as it was given."""

        def apply(self, request):
            return request.with_headers(Authorization="Bearer s3cret…token")

    mock = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    if mode == "sync":
        transport = HttpxTransport(httpx.Client(transport=mock))
    else:
        transport = AsyncHttpxTransport(httpx.AsyncClient(transport=mock))
    client = Client(Unchecked(), base_url="https://api.test", transport=transport)
    clock = instant(client)
    fetch = client.fetch if mode == "sync" else lambda path: asyncio.run(client.afetch(path))
    with pytest.raises(NetworkError, match="outside ASCII") as caught:
        fetch("a")
    shown = "".join(
        traceback.format_exception(type(caught.value), caught.value, caught.value.__traceback__)
    )
    assert "s3cret" not in shown
    assert clock.sleeps == []
    assert client.stats.requests == 1


def test_a_variable_of_only_whitespace_is_missing():
    class Strict(Toy):
        def __init__(self, token: str, **options):
            super().__init__(token, **options)

    with pytest.raises(ConfigurationError, match="SOCIALREAPER_TOY_TOKEN"):
        Strict.from_env(environ={"SOCIALREAPER_TOY_TOKEN": " \n"})


def test_a_header_the_http_library_refuses_is_not_retried_or_shown(caplog):
    class Unchecked(Auth):
        """Like a platform's own auth that adds a value as it was given."""

        def apply(self, request):
            return request.with_headers(Authorization="Bearer s3cret-token\n")

        def secrets(self):
            return ("s3cret-token\n",)

    with serve(Answer) as (address, _):
        client = Client(Unchecked(), base_url=address)
        clock = instant(client)
        with (
            caplog.at_level(logging.DEBUG, logger="socialreaper"),
            pytest.raises(NetworkError) as caught,
        ):
            client.fetch("a")
        client.close()
    shown = "".join(
        traceback.format_exception(type(caught.value), caught.value, caught.value.__traceback__)
    )
    assert "LocalProtocolError" in str(caught.value)
    assert "s3cret-token" not in shown
    assert "s3cret-token" not in caplog.text
    assert clock.sleeps == []
    assert isinstance(caught.value.__cause__, TransportError)


# -- from_env -----------------------------------------------------------------


def test_from_env_reads_prefixed_variables():
    client = Toy.from_env(
        environ={"SOCIALREAPER_TOY_TOKEN": "abc", "SOCIALREAPER_TOY_REGION": "eu"}
    )
    assert client._auth.value == "abc"
    assert client.region == "eu"


def test_from_env_names_the_missing_variable():
    class Strict(Toy):
        def __init__(self, token: str, **options):
            super().__init__(token, **options)

    with pytest.raises(ConfigurationError, match="SOCIALREAPER_TOY_TOKEN"):
        Strict.from_env(environ={})
    assert Toy.from_env(environ={})._auth.value == "good-token"


def test_an_option_can_stand_in_for_a_required_variable():
    class Strict(Toy):
        def __init__(self, token: str, region: str | None = None, **options):
            super().__init__(token, region, **options)

    assert Strict.from_env(environ={}, token="given")._auth.value == "given"
    with pytest.raises(ConfigurationError, match="SOCIALREAPER_TOY_TOKEN"):
        Strict.from_env(environ={}, token=None)

    from socialreaper import Mastodon, Twitch

    mastodon = Mastodon.from_env(environ={}, instance_url="https://mastodon.example")
    assert mastodon._base_url == "https://mastodon.example"
    twitch = Twitch.from_env(environ={}, client_id="the-id", client_secret="the-secret")
    assert twitch._auth.client_id == "the-id"


def test_from_env_loads_an_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SOCIALREAPER_TOY_TOKEN", raising=False)
    monkeypatch.setenv("SOCIALREAPER_TOY_REGION", "from-environment")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# a comment\n"
        "SOCIALREAPER_TOY_TOKEN='quoted value'\n"
        "export SOCIALREAPER_TOY_REGION=from-file\n"
    )
    client = Toy.from_env(env_file=env_file)
    assert client._auth.value == "quoted value"
    assert client.region == "from-environment"
    assert "SOCIALREAPER_TOY_TOKEN" not in os.environ


def test_from_env_reads_the_env_file_in_the_current_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("SOCIALREAPER_TOY_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text('SOCIALREAPER_TOY_TOKEN="from file"  # the test token\n')
    assert Toy.from_env()._auth.value == "from file"


def test_an_empty_variable_does_not_hide_the_env_files_value(tmp_path):
    env_file = tmp_path / "toy.env"
    env_file.write_text("SOCIALREAPER_TOY_TOKEN=from-file\nSOCIALREAPER_TOY_REGION=eu\n")
    for empty in ("", " \n"):
        environ = {"SOCIALREAPER_TOY_TOKEN": empty, "SOCIALREAPER_TOY_REGION": "us"}
        client = Toy.from_env(env_file=env_file, environ=environ)
        assert (client._auth.value, client.region) == ("from-file", "us")


def test_load_env_file_sets_the_variables_that_are_not_set_yet(tmp_path, monkeypatch):
    monkeypatch.setenv("SOCIALREAPER_TOY_REGION", "from-environment")
    # Both are put back as they were after the test, whatever sets them meanwhile.
    monkeypatch.setenv("SOCIALREAPER_TOY_TOKEN", "")
    monkeypatch.delenv("SOCIALREAPER_TOY_TOKEN")
    env_file = tmp_path / "toy.env"
    env_file.write_text("SOCIALREAPER_TOY_TOKEN=abc\nSOCIALREAPER_TOY_REGION=from-file\n")
    held = {"SOCIALREAPER_TOY_TOKEN": "abc", "SOCIALREAPER_TOY_REGION": "from-file"}

    assert credentials.load_env_file(env_file) == held
    assert os.environ["SOCIALREAPER_TOY_TOKEN"] == "abc"
    assert os.environ["SOCIALREAPER_TOY_REGION"] == "from-environment"
    assert credentials.load_env_file(env_file, override=True) == held
    assert os.environ["SOCIALREAPER_TOY_REGION"] == "from-file"
    assert credentials.load_env_file(tmp_path / "nowhere.env") == {}


def test_from_env_complains_about_a_missing_env_file(tmp_path):
    with pytest.raises(ConfigurationError, match="no env file"):
        Toy.from_env(env_file=tmp_path / "nowhere.env")


def test_options_win_over_the_environment():
    client = Toy.from_env(
        environ={"SOCIALREAPER_TOY_TOKEN": "abc"}, token="given", retry=Retry(attempts=9)
    )
    assert client._auth.value == "given"
    assert client.retry == Retry(attempts=9)


def test_from_env_takes_a_page_size():
    assert Toy.from_env(environ={}, page_size=25).page_size == 25
    assert Toy.from_env(environ={}).page_size is None


# -- page size -------------------------------------------------------------


def test_a_request_asks_for_the_endpoints_most_or_what_the_limit_needs():
    client, _, _ = toy()
    assert client.page_size is None
    assert client._page_size(None, 100) == 100
    assert client._page_size(30, 100) == 30
    assert client._page_size(500, 100) == 100
    assert client._page_size(0, 100) == 1


def test_the_page_size_caps_every_endpoint():
    client, _, _ = toy(page_size=25)
    assert client._page_size(None, 100) == 25
    assert client._page_size(None, 20) == 20
    assert client._page_size(10, 100) == 10
    assert client._page_size(500, 100) == 25
    client.page_size = 50
    assert client._page_size(None, 100) == 50


def test_a_page_is_never_smaller_than_the_endpoints_least():
    client, _, _ = toy(page_size=3)
    assert client._page_size(None, 100, minimum=5) == 5
    assert client._page_size(2, 100, minimum=5) == 5
    assert client._page_size(None, 100, minimum=1) == 3


@pytest.mark.parametrize("value", [0, -5, 2.5, "10", True])
def test_a_page_size_must_be_a_number_of_1_or_more(value):
    with pytest.raises(ConfigurationError, match="page_size"):
        toy(page_size=value)


# -- lifecycle -------------------------------------------------------------


def test_context_managers_close_owned_transports():
    with Toy() as client:
        transport = client._sync_transport()
    assert transport._client.is_closed

    async def scenario():
        async with Toy() as client:
            transport = client._async_transport()
        return transport._client.is_closed

    assert asyncio.run(scenario())


def test_a_transport_must_support_the_mode_used():
    class SyncOnly:
        def send(self, request):
            return json_response({})

        def close(self):
            pass

    client = Client(base_url="https://api.test", transport=SyncOnly())
    assert client.fetch("a") == {}
    with pytest.raises(ConfigurationError):
        asyncio.run(client.afetch("a"))


def test_error_text_mentions_what_matters():
    client, server, _ = toy()
    server.failures.append((429, {"Retry-After": "5000"}))
    with pytest.raises(ApiError) as caught:
        client.fetch("posts", params={"q": "x"})
    text = str(caught.value)
    assert "toy" in text
    assert "HTTP 429" in text
    assert "retry after 5000s" in text
    assert "GET posts?q=x" in text
    # A short wait keeps a decimal, so that half a second is not shown as none.
    assert "retry after 0.5s" in str(RateLimitError("slow", retry_after=0.5))


def test_credentials_only_go_to_the_api_host():
    client, _, _ = toy()
    transport = client._transport
    transport._handler = lambda request: json_response({})
    client.fetch("https://toy.test/api/posts")
    client.fetch("https://elsewhere.test/collect?id=1")
    to_api, elsewhere = transport.requests
    assert to_api.headers["Authorization"] == "Bearer good-token"
    assert "Authorization" not in elsewhere.headers
    assert elsewhere.headers["User-Agent"].startswith("socialreaper/")


def test_credentials_go_over_https_or_to_the_base_urls_own_address():
    client, _, _ = toy()
    transport = client._transport
    transport._handler = lambda request: json_response({})
    for url in (
        "https://toy.test/api/posts",
        "https://TOY.test:443/api/posts",
        "http://toy.test/api/posts",
        "https://toy.test:8443/api/posts",
        "http://toy.test:443/api/posts",
    ):
        client.fetch(url)
    assert ["Authorization" in r.headers for r in transport.requests] == [
        True,
        True,
        False,
        False,
        False,
    ]

    transport = MockTransport(lambda request: json_response({}))
    local = Toy(base_url="http://localhost:8080/api", transport=transport)
    for url in (
        "posts",
        "http://localhost:8080/api/posts",
        "http://localhost:9090/api/posts",
        "http://localhost/api/posts",
        "http://localhost:80/api/posts",
        "https://localhost/api/posts",
    ):
        local.fetch(url)
    assert ["Authorization" in r.headers for r in transport.requests] == [
        True,
        True,
        False,
        False,
        False,
        False,
    ]

    transport = MockTransport(lambda request: json_response({}))
    ported = Toy(base_url="https://toy.test:8443/api", transport=transport)
    for url in (
        "posts",
        "https://TOY.test:8443/api/posts",
        "https://toy.test/api/posts",
        "https://toy.test:443/api/posts",
        "http://toy.test:8443/api/posts",
    ):
        ported.fetch(url)
    assert ["Authorization" in r.headers for r in transport.requests] == [
        True,
        True,
        False,
        False,
        False,
    ]


@pytest.mark.parametrize("address", ["api.test", "api.test:8443", "[::1]:8443"])
def test_a_password_in_the_base_url_does_not_keep_the_key_from_its_host(address):
    class Named(Client):
        def _credential_hosts(self):
            return {f"user:pa55@{address}"}

    for kind in (Client, Named):
        transport = MockTransport(lambda request: json_response({}))
        base_url = f"https://user:pa55@{address}"
        client = kind(HeaderAuth("X-Api-Key", "k"), base_url=base_url, transport=transport)
        client.fetch("posts")
        client.fetch(f"https://{address}/posts")
        client.fetch("https://user:pa55@api.test:9443/posts")
        assert ["X-Api-Key" in r.headers for r in transport.requests] == [True, True, False]


def test_a_password_in_the_base_url_and_a_key_both_reach_the_api(mode):
    with serve(Answer) as (address, server):
        base_url = address.replace("http://", "http://user:pa55@")
        run(Client(HeaderAuth("X-Api-Key", "k"), base_url=base_url), mode, "posts")
    (_, headers), *_ = server.seen
    assert (headers["authorization"], headers["x-api-key"]) == ("Basic dXNlcjpwYTU1", "k")


@pytest.mark.parametrize("login", ["user:pa55'word", "pa55'word", ":pa55'word"])
def test_a_password_in_the_base_url_is_refused_next_to_a_token(fetch, login):
    def tokens(request: Request):
        return json_response({"access_token": "t", "expires_in": 3600})

    for auth, sent in [
        (BearerAuth("tok"), 0),
        (HeaderAuth("authorization", "tok"), 0),
        # Whether it sends the header is known once it has a token.
        (ClientCredentialsAuth("https://id.test/token", "id", "secret"), 1),
    ]:
        transport = MockTransport(tokens)
        client = Client(auth, base_url=f"https://{login}@gw.test:8443/v1", transport=transport)
        with pytest.raises(ConfigurationError, match=r"request to gw\.test:8443\.") as caught:
            fetch(client, "posts")
        assert "pa55" not in str(caught.value)
        assert len(transport.requests) == sent


def test_a_password_in_the_base_url_is_for_clients_without_a_token():
    transport = MockTransport(lambda request: json_response({}))
    client = Client(base_url="https://user:pa55@gw.test/v1", transport=transport)
    client.fetch("posts")
    assert transport.requests[0].url == "https://user:pa55@gw.test/v1/posts"
    # The caller's own header would be replaced as well.
    with pytest.raises(ConfigurationError, match="Authorization"):
        client.fetch("posts", headers={"Authorization": "Bearer tok"})


@pytest.mark.parametrize(
    ("base_url", "location"),
    [
        ("https://toy.test:8443/api", "https://toy.test/landed"),
        ("http://localhost:8080/api", "http://localhost/landed"),
        ("https://toy.test/api", "https://toy.test:8443/landed"),
    ],
)
def test_a_redirect_between_ports_leaves_the_credentials_behind(base_url, location):
    def handle(request: Request):
        if request.url.endswith("/hop"):
            return json_response(None, 302, {"Location": location})
        return json_response({})

    transport = MockTransport(handle)
    Toy(base_url=base_url, transport=transport).fetch("hop")
    hop, landed = transport.requests
    assert hop.headers["Authorization"] == "Bearer good-token"
    assert landed.url == location
    assert "Authorization" not in landed.headers


def test_redirects_are_followed_with_credentials_only_where_they_may_go(mode):
    with serve(Answer) as (api, api_server), serve(Answer, "localhost") as (other, other_server):
        api_server.redirects = {"/same": "/landed", "/away": f"{other}/landed"}
        client = Client(HeaderAuth("X-Api-Key", "s3cret-key"), base_url=api)
        assert run(client, mode, "same", "away") == [{"items": [{"id": "p0"}]}] * 2
    assert [(path, headers.get("x-api-key")) for path, headers in api_server.seen] == [
        ("/same", "s3cret-key"),
        ("/landed", "s3cret-key"),
        ("/away", "s3cret-key"),
    ]
    assert [(path, headers.get("x-api-key")) for path, headers in other_server.seen] == [
        ("/landed", None)
    ]


def test_how_redirects_are_followed():
    def handle(request: Request):
        if request.url.endswith("/see-other"):
            return json_response(None, 303, {"Location": "/found?page=2"})
        if request.url.endswith("/temporary"):
            return json_response(None, 307, {"Location": "https://api.test/v2/kept"})
        if request.url.endswith("/loop"):
            return json_response(None, 302, {"Location": "/loop"})
        if request.url.endswith("/nowhere"):
            return json_response(None, 302)
        return json_response({"ok": True})

    transport = MockTransport(handle)
    client = Client(
        HeaderAuth("X-Api-Key", "k"), base_url="https://api.test/v1", transport=transport
    )
    instant(client)
    client.fetch("see-other", method="POST", json={"a": 1})
    found = transport.requests[-1]
    assert (found.method, found.url, found.params, found.json) == (
        "GET",
        "https://api.test/found",
        {"page": "2"},
        None,
    )
    assert found.headers["X-Api-Key"] == "k"
    client.fetch("temporary", method="POST", json={"a": 1})
    kept = transport.requests[-1]
    assert (kept.method, kept.url, kept.json) == ("POST", "https://api.test/v2/kept", {"a": 1})
    with pytest.raises(NetworkError, match="redirects"):
        client.fetch("loop")
    with pytest.raises(ApiError) as caught:
        client.fetch("nowhere")
    assert caught.value.status == 302
    assert client.stats.retries == 0


@pytest.mark.parametrize(
    ("location", "shown"),
    [
        ("https://[bad", "https://[bad"),
        ("//[bad/x", "//[bad/x"),
        ("https://user:pa55@[bad/x?api_key=s3cret-key", "https://REDACTED@[bad/x"),
        ("https://user:pa55@ex\u2100mple.test/x", "https://REDACTED@ex\u2100mple.test/x"),
    ],
)
def test_a_redirect_to_a_malformed_url_is_a_network_error(fetch, location, shown):
    transport = redirecting(location)
    client = Client(
        QueryAuth("api_key", "s3cret-key"), base_url="https://api.test", transport=transport
    )
    clock = instant(client)
    with pytest.raises(NetworkError) as caught:
        fetch(client, "start")
    assert str(caught.value) == f"redirected to a malformed URL, {shown!r} [GET start]"
    assert (len(transport.requests), clock.sleeps) == (1, [])


@pytest.mark.parametrize(
    "client",
    [
        Client(CookieAuth("sid=abcd"), base_url="https://api.test"),
        # These read the URL in a hook or in their auth.
        Bluesky(),
        GitHub("t"),
        HackerNews(),
        StackExchange(),
        Threads("t"),
        Tumblr("k"),
        X("t"),
    ],
    ids=lambda client: client.name or "client",
)
def test_a_malformed_url_is_a_network_error(collect, fetch, client):
    client._transport = MockTransport([])
    for url in ("https://[bad/x", "https://user:pa55@ex\u2100mple.test/x"):
        with pytest.raises(NetworkError, match="the URL is malformed") as caught:
            fetch(client, url)
        assert "pa55" not in str(caught.value)
        assert not caught.value.__cause__.retryable
        with pytest.raises(NetworkError, match="the URL is malformed"):
            collect(client.paginate(url))


def test_a_query_stopped_by_a_malformed_redirect_has_a_checkpoint():
    client, server, _ = toy(ToyServer(posts=5, page_size=2))
    moved = json_response(None, 302, {"Location": "https://[bad"})
    client._transport._handler = lambda r: moved if r.params.get("cursor") else server(r)
    items = iter(client.posts())
    assert [next(items)["id"], next(items)["id"]] == ["p0", "p1"]
    with pytest.raises(NetworkError) as caught:
        next(items)
    client._transport._handler = server
    rest = client.posts().resume(caught.value.checkpoint).collect()
    assert [item["id"] for item in rest] == ["p2", "p3", "p4"]


def test_a_malformed_base_url_is_a_configuration_error():
    with pytest.raises(ConfigurationError, match="base_url") as caught:
        Client(base_url="https://user:pa55@[bad/v1")
    assert "pa55" not in str(caught.value)


CALLERS_HEADERS = {
    "Authorization": "Bearer user-secret",
    "Cookie": "session=user-session",
    "X-Api-Key": "user-key",
    "X-Foo-Api-Key": "user-foo-key",
    "Accept": "application/json",
}


def redirecting(location: str) -> MockTransport:
    """A transport that redirects ``/start`` to ``location`` and answers anything else."""

    def handle(request: Request):
        if request.url.endswith("/start"):
            return json_response(None, 302, {"Location": location})
        return json_response({"ok": True})

    return MockTransport(handle)


@pytest.mark.parametrize(
    ("start", "location"),
    [
        ("https://api.test/start", "https://evil.test/next"),
        ("https://api.test/start", "http://api.test/plain"),
        ("https://elsewhere.test/start", "https://evil.test/next"),
    ],
)
def test_a_redirect_to_another_origin_drops_the_callers_credential_headers(start, location):
    transport = redirecting(location)
    client = Client(HeaderAuth("X-Auth-Key", "k"), base_url="https://api.test", transport=transport)
    client.fetch(start, headers=CALLERS_HEADERS)
    first, then = transport.requests
    assert first.headers.items() >= CALLERS_HEADERS.items()
    assert then.url == location
    assert {name for name in then.headers if name != "User-Agent"} == {"Accept"}


@pytest.mark.parametrize(
    ("start", "location"),
    [
        ("https://api.test/start", "/next"),
        ("https://elsewhere.test/start", "https://elsewhere.test/next"),
        ("https://api.test/start", "https://mirror.api.test/next"),
    ],
)
def test_a_redirect_keeps_the_callers_headers_where_credentials_may_go(start, location):
    class TwoHosts(Client):
        def _credential_hosts(self):
            return {"api.test", "mirror.api.test"}

    transport = redirecting(location)
    client = TwoHosts(base_url="https://api.test", transport=transport)
    client.fetch(start, headers=CALLERS_HEADERS)
    assert transport.requests[1].headers.items() >= CALLERS_HEADERS.items()


@pytest.mark.parametrize(
    "locations",
    [
        ["https://new.test/x?q=cats&api_key=s3cret-key"],
        ["http://api.test/x?q=cats&api_key=s3cret-key"],
        ["https://new.test/x?api_key=s3cret-key&q=cats&api_key=s3cret-key"],
        ["/y?q=cats&api_key=s3cret-key", "https://new.test/x?q=cats&api_key=s3cret-key"],
        ["https://new.test/x?q=cats&api_key=s3cret-key", "https://third.test/x?q=cats"],
    ],
)
def test_a_redirect_that_repeats_the_key_does_not_take_it_elsewhere(fetch, locations):
    answers = [json_response(None, 301, {"Location": location}) for location in locations]
    transport = MockTransport([*answers, json_response({"ok": True})])
    auth = QueryAuth("api_key", "s3cret-key")
    client = Client(auth, base_url="https://api.test", transport=transport)
    assert fetch(client, "x?q=cats") == {"ok": True}
    for request in transport.requests:
        own = request.url.startswith("https://api.test/")
        assert request.params == {"q": "cats", **({"api_key": "s3cret-key"} if own else {})}


def test_a_redirect_that_repeats_the_key_on_the_same_host_gets_it_once():
    location = "/y?api_key=s3cret-key&page=2"
    transport = MockTransport([json_response(None, 302, {"Location": location}), json_response({})])
    client = Client(
        QueryAuth("api_key", "s3cret-key"), base_url="https://api.test", transport=transport
    )
    client.fetch("x")
    landed = transport.requests[1]
    assert (landed.url, landed.params) == (
        "https://api.test/y",
        {"page": "2", "api_key": "s3cret-key"},
    )


def test_a_redirect_keeps_the_parameters_that_the_auth_did_not_add():
    location = "https://new.test/x?key=the-callers&api_key=another&q=cats&q=dogs"
    transport = MockTransport([json_response(None, 302, {"Location": location}), json_response({})])
    client = Client(
        QueryAuth("api_key", "s3cret-key"), base_url="https://api.test", transport=transport
    )
    client.fetch("x", params={"key": "the-callers"})
    assert transport.requests[1].params == {
        "key": "the-callers",
        "api_key": "another",
        "q": ["cats", "dogs"],
    }


class Linked(Client):
    """Its API gives the address of the next page."""

    base_url = "https://api.test"

    def _page(self, response):
        body = response.json()
        following = Request.from_url(body["next"]) if body.get("next") else None
        return Page(body["items"], following)


@pytest.mark.parametrize("arrives", ["next link", "redirect", "redirect of another host"])
@pytest.mark.parametrize(
    ("link", "sent"),
    [
        ("https://new.test/y?q=cats&app_key=s3cret%2Fa%2Bb", {"q": "cats"}),
        ("https://new.test/y?q=cats&app_key=s3cret/a+b", {"q": "cats"}),
        ("https://new.test/y?q=cats&App-Key=s3cret%252Fa%252Bb", {"q": "cats"}),
        ("https://new.test/y?app_key=mine&app_key=s3cret%2Fa%2Bb", {"app_key": ["mine"]}),
        ("https://new.test/y?token=s3cret%2Fa%2Bb&page_token=2", {"page_token": "2"}),
        ("http://api.test/y?q=cats&app_key=s3cret%2Fa%2Bb", {"q": "cats"}),
        (
            "https://new.test/y?app_key=mine&token=2&key=a",
            {"app_key": "mine", "token": "2", "key": "a"},
        ),
    ],
)
def test_a_link_that_repeats_the_key_does_not_take_it_to_another_host(collect, arrives, link, sent):
    def handle(request: Request):
        if request.url.endswith("/y"):
            return json_response({"items": []})
        if arrives == "next link":
            return json_response({"items": [{"id": 1}], "next": link})
        if arrives == "redirect" or request.url.endswith("/hop"):
            return json_response(None, 302, {"Location": link})
        return json_response(None, 307, {"Location": "https://new.test/hop"})

    transport = MockTransport(handle)
    auth = QueryAuth("app_key", "s3cret/a+b")
    collect(Linked(auth, transport=transport).paginate("x"))
    assert transport.requests[0].params == {"app_key": "s3cret/a+b"}
    assert transport.requests[-1].url == link.partition("?")[0]
    assert transport.requests[-1].params == sent


@pytest.mark.parametrize("url", ["https://new.test/x", "http://api.test/x"])
def test_what_the_client_holds_goes_to_no_other_host_wherever_the_caller_put_it(url):
    transport = MockTransport(lambda request: json_response({}))
    client = Linked(BearerAuth("s3cret-token"), transport=transport)
    given = {
        "params": {"access_token": "s3cret-token", "q": "s3cret-token"},
        "json": {
            "auth": [{"token": ["s3cret-token"], "id": 1}],
            "secret": {"value": "s3cret-token"},
        },
        "data": {"api_key": "s3cret-token", "password": "mine", "secret": ["s3cret-token", "mine"]},
    }
    client.send(Request("POST", url, **given))
    client.send(Request("POST", "x", **given))
    other, own = transport.requests
    assert (other.params, other.json, other.data) == (
        {"q": "s3cret-token"},
        {"auth": [{"id": 1}], "secret": {}},
        {"password": "mine", "secret": ["mine"]},
    )
    assert (own.params, own.json, own.data) == tuple(given.values())


def test_a_redirect_does_not_take_a_credential_in_a_body_to_another_host():
    location = "https://new.test/x"
    transport = MockTransport([json_response(None, 307, {"Location": location}), json_response({})])
    client = Linked(QueryAuth("app_key", "s3cret-key"), transport=transport)
    client.fetch("x", method="POST", json={"app_key": "s3cret-key", "q": "cats"})
    first, then = transport.requests
    assert (first.json, then.json) == ({"app_key": "s3cret-key", "q": "cats"}, {"q": "cats"})


@pytest.mark.parametrize("credentials", [True, False])
def test_an_auth_can_send_what_it_holds_to_another_host(credentials):
    class Renewed(QueryAuth):
        def ready(self, now):
            return self.value == "new-key"

        def acquire(self, client):
            request = Request.get("https://login.test/renew", app_key=self.value)
            response = yield from client._follow(request, credentials=credentials, ensure=False)
            self.value = response.json()["key"]

        def secrets(self):
            return ("old-key", self.value)

    away = {"Location": "https://new.test/x?app_key=old-key&step=2"}
    answers = [json_response(None, 302, away), json_response({"key": "new-key"}), json_response({})]
    transport = MockTransport(answers)
    Linked(Renewed("app_key", "old-key"), transport=transport).fetch("x")
    assert [(request.url, request.params) for request in transport.requests] == [
        ("https://login.test/renew", {"app_key": "old-key"}),
        ("https://new.test/x", {"step": "2"}),
        ("https://api.test/x", {"app_key": "new-key"}),
    ]


def test_a_client_can_be_used_in_one_event_loop_after_another():
    with serve(Answer) as (address, _):
        client = Toy(base_url=address, retry=Retry(attempts=0))
        with warnings.catch_warnings():
            # The connections of a loop that has closed can only be dropped.
            warnings.simplefilter("ignore", ResourceWarning)
            first = asyncio.run(client.posts().acollect())
            second = asyncio.run(client.posts().acollect())
            asyncio.run(client.aclose())
            gc.collect()
    assert first == second == [{"id": "p0"}]


def test_a_platform_can_name_more_credential_hosts():
    class TwoHosts(Toy):
        def _credential_hosts(self):
            return {"toy.test", "mirror.toy.test"}

    transport = MockTransport(lambda request: json_response({}))
    client = TwoHosts(transport=transport)
    client.fetch("https://mirror.toy.test/api/posts")
    assert transport.requests[0].headers["Authorization"] == "Bearer good-token"


def test_cookies_set_by_an_api_are_not_sent_back(tmp_path):
    import http.server
    import threading

    seen: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Cookie"))
            self.send_response(200)
            self.send_header("Set-Cookie", "tracker=abc; Path=/")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as client:
            client.fetch("a")
            client.fetch("b")

        async def twice():
            async with Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as client:
                await client.afetch("a")
                await client.afetch("b")

        asyncio.run(twice())
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [None, None, None, None]


def test_a_platform_can_turn_off_tls_session_tickets():
    import ssl

    from socialreaper.platforms.tumblr import Tumblr

    assert Client._tls() is None
    context = Tumblr._tls()
    assert context is not None
    assert context.options & ssl.OP_NO_TICKET
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_error_codes_and_messages_from_common_body_shapes():
    client = Client(base_url="https://api.test", transport=MockTransport([]))
    for body, expected in [
        ({"error": "Record not found"}, (None, "Record not found")),
        (
            {"error": "invalid_token", "error_description": "The token expired"},
            ("invalid_token", "The token expired"),
        ),
        ({"error": "not_found"}, ("not_found", "not_found")),
        ({"error": {"code": 190, "message": "Session expired"}}, (190, "Session expired")),
        ({"errors": [{"message": "Bad id", "code": 3}]}, (3, "Bad id")),
        ({"message": "Not Found"}, (None, "Not Found")),
    ]:
        assert client._error_details(json_response(body, 400)) == expected, body
    assert client._error_details(json_response(text="<html>oops</html>", status=502)) == (
        None,
        "<html>oops</html>",
    )


def test_concurrent_queries_fetch_credentials_once():
    calls = {"token": 0}

    async def scenario():
        async def handle(request):
            await asyncio.sleep(0)
            if request.url == "https://id.test/token":
                calls["token"] += 1
                await asyncio.sleep(0.01)
                return json_response({"access_token": "t", "expires_in": 3600})
            return json_response({"ok": True})

        class AsyncMock:
            async def asend(self, request):
                return await handle(request)

            async def aclose(self):
                pass

        auth = ClientCredentialsAuth("https://id.test/token", "id", "secret")
        client = Client(auth, base_url="https://api.test", transport=AsyncMock())
        await asyncio.gather(*(client.afetch(f"r{n}") for n in range(5)))

    asyncio.run(scenario())
    assert calls["token"] == 1


def test_concurrent_queries_refused_the_same_token_renew_it_once():
    state = {"issued": 0, "refused": 0}

    class AsyncMock:
        async def asend(self, request):
            if request.url == "https://id.test/token":
                state["issued"] += 1
                issued = state["issued"]
                await asyncio.sleep(0.01)
                return json_response({"access_token": f"token-{issued}", "expires_in": 3600})
            token = request.headers["Authorization"]
            if token == "Bearer token-1":
                # The first refusal comes soon, the others after a new token was issued.
                state["refused"] += 1
                await asyncio.sleep(0.01 if state["refused"] == 1 else 0.1)
                return json_response({"error": {"message": "expired"}}, 401)
            return json_response({"token": token})

        async def aclose(self):
            pass

    async def scenario():
        auth = ClientCredentialsAuth("https://id.test/token", "id", "secret")
        client = Client(auth, base_url="https://api.test", transport=AsyncMock())
        instant(client)
        return await asyncio.gather(*(client.afetch(f"r{n}") for n in range(5)))

    answers = asyncio.run(scenario())
    assert answers == [{"token": "Bearer token-2"}] * 5
    assert state == {"issued": 2, "refused": 5}


def test_tokens_fetched_while_recording_are_scrubbed():
    from socialreaper.testing import Cassette, RecordingTransport, Scrubber

    def handle(request):
        if request.url == "https://id.test/token":
            return json_response({"access_token": "fresh-token-123", "expires_in": 3600})
        return json_response({"echo": "your token is fresh-token-123"})

    cassette = Cassette("unused.json")
    scrubber = Scrubber()
    auth = ClientCredentialsAuth("https://id.test/token", "id", "secret")
    transport = RecordingTransport(MockTransport(handle), cassette, scrubber)
    client = Client(auth, base_url="https://api.test", transport=transport)
    scrubber.more = client._auth.secrets
    client.fetch("a")
    assert "fresh-token-123" not in json.dumps(cassette.interactions)


def test_credentials_in_urls_are_hidden_from_httpx_logs(caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    logging.getLogger("httpx").info(
        'HTTP Request: %s %s "%s"', "GET", "https://api.test/posts?api_key=s3cret-value&q=1", "200"
    )
    logging.getLogger("httpx").info("GET https://api.test/posts?subscription-key=s3cret-value")
    assert "s3cret-value" not in caplog.text
    assert "api_key=REDACTED&q=1" in caplog.text


@pytest.mark.parametrize(
    ("name", "sent"),
    [
        ("App_Key", "App_Key"),
        ("auth[token]", "auth%5Btoken%5D"),
        ("$key", "%24key"),
        ("CL\u00c9 1", "CL%C3%89+1"),
        ("-k", "-k"),
    ],
)
def test_a_query_auths_parameter_is_hidden_from_httpx_logs_whatever_its_name(caplog, name, sent):
    caplog.set_level(logging.INFO, logger="httpx")
    with serve(Answer) as (address, server):
        client = Client(QueryAuth(name, "abc+/=s3cret"), base_url=address)
        with client:
            client.fetch("x", params={"q": 1})
    assert server.seen[0][0] == f"/x?q=1&{sent}=abc%2B%2F%3Ds3cret"
    assert "s3cret" not in caplog.text
    assert f"x?q=1&{sent}=REDACTED " in caplog.text


def test_a_token_given_as_a_parameter_is_hidden_from_logs_and_errors(caplog):
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpx").info(
        'HTTP Request: %s %s "%s"', "GET", "https://api.test/debug_token?input_token=s3cret", "400"
    )
    client = Client(base_url="https://api.test", transport=MockTransport([json_response({}, 400)]))
    with pytest.raises(BadRequestError) as caught:
        client.fetch("debug_token", params={"input_token": "s3cret-token", "fields": "a"})
    assert "s3cret" not in caplog.text
    assert "s3cret" not in str(caught.value)
    assert "debug_token?input_token=REDACTED&fields=a" in str(caught.value)


TOKEN = "s3cret|token+1"


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (json_response({"error": {"message": f"bad token {TOKEN}"}}, 400), "bad token REDACTED"),
        (json_response({"error": {"message": "no", "code": TOKEN}}, 400), "no .*code REDACTED"),
        (json_response(text=f"<p>{TOKEN}</p>", status=400), "<p>REDACTED</p>"),
        (json_response(text=f"<p>{TOKEN}</p>"), "expected JSON but got: '<p>REDACTED</p>'"),
        (json_response(text="/x?t=s3cret%7Ctoken%2B1", status=400), r"/x\?t=REDACTED"),
        # Neither half of a token at the end of the excerpt is left.
        (json_response(text="x" * 190 + TOKEN, status=400), "x{190}REDACTED "),
        (json_response(text="x" * 190 + TOKEN), "x{190}REDACTED'"),
    ],
)
def test_a_credential_the_api_repeats_is_hidden_from_its_error(fetch, answer, shown):
    client = Toy(TOKEN, transport=MockTransport([answer]), retry=Retry(attempts=0))
    with pytest.raises(ApiError, match=shown) as caught:
        fetch(client, "posts")
    error = caught.value
    assert "s3cret" not in f"{error} {error!r} {error.message} {error.code} {error.args}"
    # What the API sent is there for whoever asks for it.
    assert "s3cret" in error.response.text


@pytest.mark.parametrize(
    "given",
    [
        {"params": {"input_token": "s3cret-token"}},
        {"headers": {"Authorization": "Bearer s3cret-token"}},
    ],
)
def test_a_credential_of_the_caller_that_the_api_repeats_is_hidden_from_its_error(given):
    answers = [json_response({"message": "bad token s3cret-token"}, 400)]
    client = Client(base_url="https://api.test", transport=MockTransport(answers))
    with pytest.raises(BadRequestError, match="bad token REDACTED"):
        client.fetch("debug_token", **given)


def test_a_header_of_the_caller_that_the_http_library_refuses_is_not_shown():
    with (
        serve(Answer) as (address, _),
        Client(base_url=address) as client,
        pytest.raises(NetworkError, match="LocalProtocolError") as caught,
    ):
        client.fetch("a", headers={"Authorization": "Bearer s3cret-token\n"})
    assert "s3cret" not in str(caught.value)


def test_a_credential_is_hidden_from_an_error_that_a_platform_builds_itself(fetch):
    class Refused(ApiError):
        def __init__(self, response):
            super().__init__(f"refused {response.text}", code=response.text)

    class Own(Toy):
        def _error(self, response):
            return Refused(response)

    client = Own("s3cret-token", transport=MockTransport([json_response(text="s3cret-token")]))
    with pytest.raises(Refused) as caught:
        fetch(client, "posts")
    assert (caught.value.message, caught.value.code) == ("refused REDACTED", "REDACTED")
    assert caught.value.args == ("refused REDACTED",)


def test_a_credential_is_hidden_from_an_error_found_while_reading_a_page(collect):
    class Reads(Toy):
        def _page(self, response):
            raise self._failure(response, message=response.json()["problem"])

    for answer in (
        json_response({"problem": "bad s3cret-token"}),
        json_response(text="s3cret-token"),
    ):
        client = Reads("s3cret-token", transport=MockTransport([answer]))
        with pytest.raises(ApiError, match="REDACTED") as caught:
            collect(client.posts())
        assert "s3cret" not in str(caught.value)


def test_a_credential_is_hidden_from_an_error_of_the_auth(fetch):
    class Login(Auth):
        def ready(self, now):
            return False

        def acquire(self, client):
            response = yield from client._follow(
                Request.get("https://api.test/login"), ensure=False
            )
            if response.ok:
                response.json()
            raise AuthenticationError(f"could not log in: {response.text}")

        def secrets(self):
            return ("s3cret-password",)

    for status in (200, 401):
        answers = [json_response(text="wrong: s3cret-password", status=status)]
        client = Client(Login(), base_url="https://api.test", transport=MockTransport(answers))
        with pytest.raises(ApiError, match="wrong: REDACTED") as caught:
            fetch(client, "posts")
        assert "s3cret" not in str(caught.value)


def test_a_pickled_error_holds_no_credential_and_its_response_still_reads_as_json():
    body = {"error": {"message": "no such route"}}
    client = Toy("s3cret-token", transport=MockTransport([json_response(body, 404)]))
    with pytest.raises(NotFoundError) as caught:
        client.fetch("nowhere")
    stored = pickle.dumps(caught.value)
    assert b"s3cret" not in stored
    error = pickle.loads(stored)  # noqa: S301 - made above
    assert str(error) == str(caught.value)
    assert error.response == caught.value.response
    assert error.response.json() == body


@pytest.mark.parametrize("duplicate", [copy.copy, copy.deepcopy, dataclasses.replace])
def test_a_copy_of_a_response_reads_as_json_and_still_hides_the_credential(duplicate):
    answers = [json_response({"items": []}), json_response(text="<p>s3cret-token</p>")]
    client = Toy("s3cret-token", transport=MockTransport(answers))
    response = client.send(Request.get("posts"))
    # Both before and after the body is parsed.
    assert duplicate(response).json() == response.json() == duplicate(response).json()
    with pytest.raises(ResponseError, match="<p>REDACTED</p>"):
        duplicate(client.send(Request.get("posts"))).json()


def test_the_fields_of_a_response_show_no_credential():
    client = Toy("s3cret-token", transport=MockTransport([json_response({})]))
    response = client.send(Request.get("posts"))
    for shown in (response, dataclasses.asdict(response), dataclasses.astuple(response)):
        assert "s3cret" not in repr(shown)


def test_a_credential_the_api_repeats_is_hidden_from_the_log(collect, caplog):
    def handle(request):
        if request.url.endswith("/comments"):
            return json_response({"error": {"message": "not with s3cret-token"}}, 403)
        if len(transport.requests) == 1:
            return json_response({"error": {"message": "too busy for s3cret-token"}}, 503)
        return json_response({"items": [{"id": "p0"}]})

    transport = MockTransport(handle)
    client = Toy("s3cret-token", transport=transport)
    instant(client)
    with caplog.at_level(logging.DEBUG, logger="socialreaper"):
        assert collect(client.posts().comments().skip_errors()) == []
    assert "too busy for REDACTED; retrying" in caplog.text
    assert "skipping after error: toy: not with REDACTED" in caplog.text
    assert "s3cret" not in caplog.text


def test_an_httpx_client_that_follows_redirects_still_leaves_them_to_socialreaper():
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "www.googleapis.com":
            return httpx.Response(302, headers={"Location": "https://elsewhere.example/v"})
        return httpx.Response(200, json={"items": []})

    own = httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True)
    client = YouTube("the-key", transport=HttpxTransport(own))
    client.fetch("videos")
    assert [request.url.host for request in seen] == ["www.googleapis.com", "elsewhere.example"]
    assert "X-Goog-Api-Key" not in seen[1].headers
