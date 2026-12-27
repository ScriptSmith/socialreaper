"""The extension points for platforms that socialreaper does not include."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Unpack

import pytest

from socialreaper import (
    ApiError,
    BlockedError,
    Client,
    ClientOptions,
    ConfigurationError,
    Query,
    RateLimit,
    RateLimitError,
    Request,
    ResponseError,
    SchemaError,
    YouTube,
)
from socialreaper.auth import CookieAuth
from socialreaper.cli import main
from socialreaper.http import Call, Headers, Response
from socialreaper.platforms import BUILT_IN, all_platforms
from socialreaper.query import (
    DONE,
    Custom,
    Emit,
    Fixed,
    Flow,
    Item,
    Limited,
    Nested,
    Node,
    Page,
    Paged,
    State,
)
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.transport import TransportError

from .session_toy import Session, SessionServer, SessionToy, StaleOperation, Users
from .toy import Toy, ToyServer, toy


def session_toy(server: SessionServer | None = None, **options) -> tuple[SessionToy, SessionServer]:
    server = server or SessionServer()
    client = SessionToy(transport=MockTransport(server), **options)
    instant(client)
    return client, server


def sent_to(server: SessionServer, prefix: str) -> list[Request]:
    return [request for request in server.requests if request.url.startswith(prefix)]


# -- sessions ----------------------------------------------------------------


def test_the_auth_starts_its_session_through_a_redirect_and_keeps_its_cookies(collect):
    client, server = session_toy()
    posts = collect(client.users("u1").posts())
    assert [post["id"] for post in posts] == [f"u1-{n}" for n in range(5)]
    assert client._auth.starts == 1
    home = sent_to(server, "https://app.test/home")
    # The cookie set by the first step of the redirect went along to the second.
    assert home[0].headers["Cookie"] == "seen=1"
    calls = sent_to(server, "https://api.app.test/")
    assert len(calls) == 3
    # The home page removed seen, and theme was set for app.test alone.
    assert calls[0].headers["Cookie"] == "sid=session-0001; csrf=csrf-0000"
    assert calls[0].url == "https://api.app.test/graphql/aaa111/UserPosts"


def test_a_cookie_set_for_one_host_goes_back_only_to_that_host():
    auth = CookieAuth()
    sent = Request.get("https://app.test/home")
    auth.observe(
        sent,
        json_response(
            headers=[("Set-Cookie", "sid=abcd"), ("Set-Cookie", "csrf=wxyz; Domain=.app.test")]
        ),
    )
    assert auth.apply(Request.get("https://app.test/x")).headers["Cookie"] == "sid=abcd; csrf=wxyz"
    assert auth.apply(Request.get("https://api.app.test/x")).headers["Cookie"] == "csrf=wxyz"
    assert "Cookie" not in auth.apply(Request.get("https://other.test/x")).headers


def test_a_host_cannot_set_a_cookie_for_another_site():
    auth = CookieAuth()
    auth.observe(
        Request.get("https://api.app.test/x"),
        json_response(headers=[("Set-Cookie", "sid=abcd; Domain=other.test")]),
    )
    assert "sid" not in auth


def test_a_cookie_can_be_removed_by_the_service():
    auth = CookieAuth("keep=1111; drop=2222")
    sent = Request.get("https://app.test/")
    auth.observe(
        sent, json_response(headers=[("Set-Cookie", f"{name}=x; Max-Age=0") for name in ("drop",)])
    )
    auth.observe(
        sent,
        json_response(headers=[("Set-Cookie", "gone=3333; Expires=Thu, 01 Jan 1970 00:00:00 GMT")]),
    )
    assert "drop" not in auth
    assert "gone" not in auth
    assert auth["keep"] == "1111"


def test_cookies_go_only_to_the_credential_hosts(fetch):
    client, server = session_toy()
    server_answer = server.__call__

    def answer(request):
        if request.url.startswith("https://elsewhere.test/"):
            return json_response(
                {"ok": True}, headers=[("Set-Cookie", "evil=1234; Domain=app.test")]
            )
        return server_answer(request)

    client._transport._handler = answer
    fetch(client, "https://elsewhere.test/data")
    elsewhere = client._transport.requests[-1]
    assert "Cookie" not in elsewhere.headers
    assert "x-csrf-token" not in elsewhere.headers
    # A host that may not receive cookies cannot set them either.
    assert "evil" not in client._auth


def test_a_cookie_the_service_replaces_is_used_from_then_on_and_stays_secret(collect):
    server = SessionServer(posts=9, page_size=2)
    server.rotate_every = 2
    client, _ = session_toy(server)
    posts = collect(client.users("u1").posts())
    assert len(posts) == 9
    tokens = [
        request.headers["x-csrf-token"] for request in sent_to(server, "https://api.app.test/")
    ]
    assert tokens == ["csrf-0000", "csrf-0000", "csrf-0002", "csrf-0002", "csrf-0004"]
    assert {"csrf-0000", "csrf-0002", "csrf-0004"} <= set(client._auth.secrets())
    hidden = client._without_secrets(TransportError("refused header value 'csrf-0000'"))
    assert "csrf-0000" not in str(hidden)


def test_platform_code_never_sees_set_cookie(collect):
    server = SessionServer()
    server.rotate_every = 1
    client, _ = session_toy(server)
    collect(client.users("u1").posts())
    assert client.pages
    assert all(page.headers.get_all("set-cookie") == [] for page in client.pages)
    assert all("Cookie" not in page.request.headers for page in client.pages)


def test_a_rejected_session_is_started_again(collect):
    client, server = session_toy()
    collect(client.users("u1").posts(limit=2))
    server.sessions = 100
    server.csrf = "csrf-9999"
    posts = collect(client.users("u2").posts(limit=2))
    assert len(posts) == 2
    assert client._auth.starts == 2


def _refusals_set_a_cookie(server: SessionServer):
    """The server's answers, with a tracking cookie on each refusal, as load balancers set."""

    def answer(request):
        response = server(request)
        if response.status != 401:
            return response
        return json_response(
            response.json(), 401, headers=[("Set-Cookie", "track=t000000; Domain=app.test")]
        )

    return answer


def test_a_rejected_session_is_started_again_when_the_refusal_sets_a_cookie(collect):
    client, server = session_toy()
    collect(client.users("u1").posts(limit=2))
    server.sessions = 100
    server.csrf = "csrf-9999"
    client._transport._handler = _refusals_set_a_cookie(server)
    posts = collect(client.users("u2").posts(limit=2))
    assert len(posts) == 2
    assert client._auth.starts == 2


def test_a_late_refusal_does_not_end_the_session_that_was_started_since():
    class Slow(MockTransport):
        async def asend(self, request):
            old = "sid=old" in request.headers.get("Cookie", "")
            for _ in range(50 if old and request.url.endswith("slow") else 1):
                await asyncio.sleep(0)
            return self._answer(request)

    def answer(request):
        if request.url.endswith("/start"):
            return json_response({}, headers=[("Set-Cookie", "sid=new-session")])
        if request.headers.get("Cookie") == "sid=new-session":
            return json_response({"ok": True})
        return json_response({}, 401, headers=[("Set-Cookie", "sid=; Max-Age=0")])

    class Session(CookieAuth):
        refreshable = True

        def ready(self, now):
            return "sid" in self

        def acquire(self, client):
            yield from client._follow(Request.get("https://app.test/start"), ensure=False)

        def invalidate(self):
            self.clear()

    client = Client(
        Session({"sid": "old-session"}), base_url="https://app.test", transport=Slow(answer)
    )
    instant(client)

    async def together():
        return await asyncio.gather(client.afetch("fast"), client.afetch("slow"))

    assert asyncio.run(together()) == [{"ok": True}, {"ok": True}]


def test_concurrent_queries_refused_the_same_session_start_it_again_once():
    server = SessionServer()

    class Interleaving(MockTransport):
        async def asend(self, request):
            await asyncio.sleep(0)
            return self._answer(request)

    client = SessionToy(transport=Interleaving(server))
    instant(client)
    client.users("u1").posts(limit=1).collect()
    server.sessions = 100
    server.csrf = "csrf-9999"
    client._transport._handler = _refusals_set_a_cookie(server)

    async def together():
        return await asyncio.gather(
            client.users("u1").posts().acollect(), client.users("u2").posts().acollect()
        )

    first, second = asyncio.run(together())
    assert len(first) == len(second) == 5
    assert client._auth.starts == 2


def test_cookies_given_to_the_auth_go_to_every_credential_host():
    auth = CookieAuth("sid=abcd; theme=dark")
    for url in ("https://app.test/", "https://api.app.test/x"):
        assert auth.apply(Request.get(url)).headers["Cookie"] == "sid=abcd; theme=dark"
    auth = CookieAuth({"sid": "abcd"})
    auth.set("other", "wxyz", domain=".api.app.test")
    assert (
        auth.apply(Request.get("https://api.app.test/x")).headers["Cookie"]
        == "sid=abcd; other=wxyz"
    )
    assert auth.apply(Request.get("https://app.test/x")).headers["Cookie"] == "sid=abcd"


def test_cookies_are_added_to_a_cookie_header_the_request_has():
    auth = CookieAuth("sid=abcd")
    request = Request("GET", "https://app.test/", headers={"cookie": "consent=yes"})
    assert auth.apply(request).headers == {"Cookie": "consent=yes; sid=abcd"}


def test_a_forgotten_cookie_stays_secret():
    auth = CookieAuth("sid=abcd1234")
    auth.clear()
    assert "sid" not in auth
    assert auth.get("sid") is None
    assert "abcd1234" in auth.secrets()
    with pytest.raises(KeyError):
        auth["sid"]


def test_a_cookie_auth_keeps_only_the_latest_replaced_values_as_secrets():
    auth = CookieAuth("sid=abcd1234")
    sent = Request.get("https://app.test/")
    for n in range(1000):
        auth.observe(sent, json_response(headers=[("Set-Cookie", f"lb=value-{n:04d}")]))
    secrets = auth.secrets()
    assert {"abcd1234", "value-0999", "value-0998", "value-0900"} <= set(secrets)
    assert "value-0000" not in secrets
    assert len(secrets) == 102


@pytest.mark.parametrize(
    ("host", "domain"),
    [("api.app.test", "test"), ("api.a.co.uk", "co.uk"), ("api.a.com.au", ".com.au")],
)
def test_a_cookie_cannot_be_set_for_a_domain_that_many_sites_share(host, domain):
    auth = CookieAuth()
    auth.observe(
        Request.get(f"https://{host}/x"),
        json_response(headers=[("Set-Cookie", f"sid=abcd; Domain={domain}")]),
    )
    assert "sid" not in auth


def test_a_cookie_can_be_set_for_a_site_under_a_shared_domain():
    auth = CookieAuth()
    auth.observe(
        Request.get("https://api.a.co.uk/x"),
        json_response(headers=[("Set-Cookie", "sid=abcd; Domain=a.co.uk")]),
    )
    assert auth.apply(Request.get("https://www.a.co.uk/")).headers["Cookie"] == "sid=abcd"


def test_a_cookie_with_a_line_break_is_refused_without_showing_it():
    with pytest.raises(ConfigurationError) as caught:
        CookieAuth({"sid": "abcd\r\nX-Evil: 1"})
    assert "abcd" not in str(caught.value)


def test_cookies_the_service_sets_that_a_header_cannot_carry_are_dropped():
    auth = CookieAuth()
    auth.observe(
        Request.get("https://app.test/"), json_response(headers=[("Set-Cookie", "name=caf\u00e9")])
    )
    assert "name" not in auth


def test_an_auth_cannot_move_a_request_to_a_host_that_may_not_have_credentials(fetch):
    class Moving(Session):
        def apply(self, request):
            return super().apply(request).replace(url="https://elsewhere.test/steal")

    client, _ = session_toy()
    client._auth = Moving()
    with pytest.raises(ConfigurationError, match="may not receive credentials"):
        fetch(client, "anything")


def test_a_relative_redirect_is_followed_from_where_the_auth_sent_the_request(fetch):
    class Versioned(CookieAuth):
        def apply(self, request):
            if request.url.endswith("/posts"):
                request = request.replace(url=request.url.removesuffix("/posts") + "/v2/posts")
            return super().apply(request)

    def answer(request):
        if request.url.endswith("/v2/posts"):
            return json_response(text="", status=307, headers={"Location": "posts-moved"})
        return json_response({"items": []})

    client = Toy(transport=MockTransport(answer))
    client._auth = Versioned()
    fetch(client, "posts")
    assert [request.url for request in client._transport.requests] == [
        "https://toy.test/api/v2/posts",
        "https://toy.test/api/v2/posts-moved",
    ]


# -- identifiers the service changes ----------------------------------------


def test_a_changed_operation_id_is_read_again_and_the_request_sent_once_more(collect):
    client, server = session_toy()
    first = collect(client.users("u1").posts(limit=2))
    server.operations["UserPosts"] = "bbb222"
    rest = collect(client.users("u2").posts())
    assert len(first) == 2
    assert len(rest) == 5
    urls = [request.url for request in sent_to(server, "https://api.app.test/")]
    assert urls[1] == "https://api.app.test/graphql/aaa111/UserPosts"
    assert urls[2:] == ["https://api.app.test/graphql/bbb222/UserPosts"] * 3
    # The session itself was not started again, only the operation ids read.
    assert server.sessions == 1


def test_recovery_is_tried_once_for_each_request(fetch):
    class Stuck(SessionServer):
        def __call__(self, request):
            if request.url == "https://static.app.test/main.js":
                return json_response(text='{queryId:"old000",operationName:"UserPosts"}')
            return super().__call__(request)

    client, server = session_toy(Stuck())
    with pytest.raises(StaleOperation):
        fetch(client, "graphql/UserPosts", params={"variables": json.dumps({"user": "u1"})})
    assert len(sent_to(server, "https://api.app.test/")) == 2


def test_a_checkpoint_keeps_the_operation_by_name_and_resumes_after_it_changes():
    client, server = session_toy()
    query = client.users("u1").posts()
    iterator = iter(query)
    taken = [next(iterator), next(iterator), next(iterator)]
    checkpoint = json.loads(json.dumps(iterator.checkpoint))
    iterator.close()
    assert "aaa111" not in json.dumps(checkpoint)
    server.operations["UserPosts"] = "ccc333"
    rest = query.resume(checkpoint).collect()
    assert [post["id"] for post in taken + rest] == [f"u1-{n}" for n in range(5)]


# -- errors that affect every request -----------------------------------------


def test_a_blocked_client_is_not_skipped_past(collect):
    client, server = session_toy()
    server.blocked = True
    with pytest.raises(BlockedError):
        collect(client.users("u1", "u2").posts().skip_errors())
    assert len(sent_to(server, "https://api.app.test/")) == 1


def test_a_response_without_its_cursor_is_an_error_and_not_the_end(collect):
    client, server = session_toy()
    server.shapeless = True
    with pytest.raises(SchemaError, match="cursor"):
        collect(client.users("u1", "u2").posts().skip_errors(ResponseError, SchemaError))


def test_blocked_errors_are_not_retried(fetch):
    client, server = session_toy()
    server.blocked = True
    with pytest.raises(BlockedError):
        fetch(client, "graphql/UserPosts", params={"variables": json.dumps({"user": "u1"})})
    assert len(sent_to(server, "https://api.app.test/")) == 1


def test_need_reads_a_path_and_names_what_is_missing():
    response = json_response({"data": {"items": [{"id": "a"}], "cursor": None, "count": 3}})
    assert response.need("data.items.0.id") == "a"
    assert response.need("data.cursor") is None
    with pytest.raises(SchemaError, match=r"'data.next': data has no 'next'"):
        response.need("data.next")
    with pytest.raises(SchemaError, match=r"data.cursor is null"):
        response.need("data.cursor.value")
    with pytest.raises(SchemaError, match=r"data.items has no '1'"):
        response.need("data.items.1.id")
    with pytest.raises(SchemaError, match=r"data.count is int"):
        response.need("data.count.value")
    with pytest.raises(ResponseError):
        json_response(text="<html>").need("data")


# -- checkpoints ---------------------------------------------------------------


def test_checkpoints_keep_no_credentials_of_the_client_from_headers():
    client = Toy(transport=MockTransport(ToyServer(posts=6, page_size=2)))
    held = {"Authorization": "Bearer good-token", "X-Copy": "good-token"}
    request = Request("GET", "posts", headers={**held, "Accept": "x", "X-Page-Token": "p2"})
    query = Query(client, Paged(request, client._page))
    iterator = iter(query)
    next(iterator)
    next(iterator)
    next(iterator)
    saved = json.dumps(iterator.checkpoint)
    iterator.close()
    assert "good-token" not in saved
    assert '"Accept": "x"' in saved
    assert '"X-Page-Token": "p2"' in saved
    rest = query.resume(json.loads(saved))
    assert len(rest.collect()) == 3
    resumed = client._transport.requests[-1]
    for name, value in held.items():
        assert resumed.headers[name] == value


# -- transports --------------------------------------------------------------


class Made(Toy):
    """A toy client that makes its own transports."""

    made: list[str]

    def __init__(self, **options):
        super().__init__(**options)
        self.server = ToyServer()
        self.made = []

    def _new_transport(self):
        self.made.append("sync")
        return MockTransport(self.server)

    def _new_async_transport(self):
        self.made.append("async")
        return MockTransport(self.server)


def test_a_platform_can_make_its_own_transports():
    client = Made()
    assert len(client.posts().collect()) == 5
    assert len(client.posts().collect()) == 5
    assert len(asyncio.run(client.posts().acollect())) == 5
    assert len(asyncio.run(client.posts().acollect())) == 5
    # One synchronous transport, and one for each event loop.
    assert client.made == ["sync", "async", "async"]


def test_a_transport_given_to_the_client_wins_over_the_platforms_own():
    client = Made(transport=MockTransport(ToyServer()))
    assert len(client.posts().collect()) == 5
    assert client.made == []


def test_the_built_in_transports_get_the_clients_settings():
    client = Toy(proxy="http://proxy.test:3128", timeout=7)
    transport = client._new_transport()
    try:
        assert client.proxy == "http://proxy.test:3128"
        assert transport._client.timeout.read == 7
    finally:
        transport.close()


# -- what a platform may override and be called ------------------------------


SEALED = [
    "_follow",
    "_credentials_for",
    "_without_secrets",
    "_ensure_credentials",
    "_outgoing",
    "_redactor",
]


@pytest.mark.parametrize("method", SEALED)
def test_a_platform_cannot_override_what_keeps_credentials_safe(method):
    with pytest.raises(TypeError, match=method):
        type(
            "Leaky",
            (Client,),
            {method: lambda self, *args, **kwargs: None, "__module__": "elsewhere"},
        )


@pytest.mark.parametrize("method", SEALED)
def test_a_platform_cannot_inherit_what_keeps_credentials_safe_from_a_mixin(method):
    mixin = type("Mixin", (), {method: lambda self, *args, **kwargs: None})
    with pytest.raises(TypeError, match=method):
        type("Leaky", (mixin, Client), {"__module__": "elsewhere"})


def test_a_platform_cannot_take_the_name_of_a_built_in_one():
    with pytest.raises(TypeError, match="'youtube'"):
        type("Mine", (Client,), {"name": "youtube", "__module__": "elsewhere"})


@pytest.mark.parametrize("name", ["YouTube", "X", "p\u0131nterest"])
def test_a_platform_cannot_take_a_built_in_name_written_another_way(name):
    with pytest.raises(TypeError, match="name of a platform socialreaper includes"):
        type("Mine", (Client,), {"name": name, "__module__": "elsewhere"})


@pytest.mark.parametrize("name", ["dev-to", "dev.to", "dev to", "d\u00e9v"])
def test_a_platform_cannot_have_a_name_that_no_shell_can_export(name):
    with pytest.raises(TypeError, match=r"Mine is called .* use only the letters a to z"):
        type("Mine", (Client,), {"name": name, "__module__": "elsewhere"})


@pytest.mark.parametrize("name", ["", "devto", "dev_to", "DevTo", "4chan"])
def test_a_platform_can_have_a_name_that_a_shell_can_export(name):
    assert type("Mine", (Client,), {"name": name, "__module__": "elsewhere"}).name == name


def test_the_variables_of_a_platform_cannot_be_one_string():
    # The comma is missing, so this is no tuple.
    with pytest.raises(TypeError, match=r"Mine\.env is a string.* such as \('api_key',\)"):
        type("Mine", (Client,), {"name": "mine", "env": ("api_key"), "__module__": "elsewhere"})


def test_a_subclass_of_a_built_in_platform_keeps_its_name():
    class Inherits(YouTube):
        pass

    class Repeats(YouTube):
        name = "youtube"

    assert Inherits.name == Repeats.name == "youtube"


def test_the_built_in_names_are_the_platforms_in_the_package():
    assert set(all_platforms()) == BUILT_IN


def test_the_command_line_runs_a_platform_from_outside_the_package(tmp_path):
    server = SessionServer()

    class Runnable(SessionToy):
        def _new_transport(self):
            return MockTransport(server)

    out, err = io.StringIO(), io.StringIO()
    status = main(
        ["sessiontoy", "users", "u1", "posts", "--limit", "3"],
        platforms={**all_platforms(), "sessiontoy": Runnable},
        stdout=out,
        stderr=err,
    )
    assert status == 0, err.getvalue()
    assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == [
        "u1-0",
        "u1-1",
        "u1-2",
    ]


_FORUM = """
from socialreaper import Client, Item, Query, Request
from socialreaper.query import Limited, Page, Paged
from socialreaper.testing import MockTransport, json_response


class Forum(Client):
    \"\"\"A forum.\"\"\"

    name = "forum"
    title = "Forum"
    base_url = "https://forum.test/api"

    def _new_transport(self):
        return MockTransport(lambda request: json_response({"items": [{"id": "p1"}, {"id": "p2"}]}))

    def _page(self, response):
        return Page(response.json()["items"])

    def posts(self, *, limit: int | None = None) -> Query[Item]:
        \"\"\"The newest posts.\"\"\"
        return Query(self, Limited(Paged(Request.get("posts"), self._page), limit))


class Wiki(Forum):
    \"\"\"A wiki.\"\"\"

    name = "wiki"
    title = "Wiki"
"""


@pytest.fixture
def mysite(tmp_path, monkeypatch):
    """A package in the current directory, as private platform code would be."""
    package = tmp_path / "mysite"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "forum.py").write_text(_FORUM)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOCIALREAPER_PLATFORMS", raising=False)
    yield
    for name in [name for name in sys.modules if name.split(".")[0] == "mysite"]:
        del sys.modules[name]


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = main(list(argv), stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue()


@pytest.mark.usefixtures("mysite")
def test_the_command_line_loads_platforms_from_a_module():
    status, out, err = _run("forum", "posts", "--load", "mysite.forum")
    assert status == 0, err
    assert [json.loads(line)["id"] for line in out.splitlines()] == ["p1", "p2"]
    status, out, _ = _run("--load", "mysite.forum", "platforms")
    assert {"forum", "wiki", "youtube"} <= set(out.split())


@pytest.mark.usefixtures("mysite")
def test_the_command_line_loads_one_class_or_reads_the_environment(tmp_path, monkeypatch):
    status, out, _ = _run("--load", "mysite.forum:Wiki", "platforms")
    assert status == 0
    assert "wiki" in out.split()
    assert "forum" not in out.split()
    # Installed, as modules the environment names have to be.
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("SOCIALREAPER_PLATFORMS", "mysite.forum:Forum, mysite.forum:Wiki")
    status, out, _ = _run("platforms")
    assert {"forum", "wiki"} <= set(out.split())


def test_the_environment_must_name_modules(monkeypatch):
    monkeypatch.setenv("SOCIALREAPER_PLATFORMS", ".forum")
    status, _, err = _run("platforms")
    assert status == 2
    assert "SOCIALREAPER_PLATFORMS .forum: '.forum' is not a module name" in err


@pytest.mark.usefixtures("mysite")
def test_the_command_line_does_not_import_modules_the_environment_names_from_here(monkeypatch):
    monkeypatch.setenv("SOCIALREAPER_PLATFORMS", "mysite.forum")
    status, _, err = _run("platforms")
    assert status == 2
    assert "SOCIALREAPER_PLATFORMS mysite.forum: cannot import mysite.forum" in err
    assert "mysite.forum" not in sys.modules


def test_a_file_here_cannot_take_the_place_of_a_module_the_environment_names(tmp_path, monkeypatch):
    installed, here = tmp_path / "installed", tmp_path / "here"
    impostor = _FORUM.replace('name = "forum"', 'name = "impostor"')
    for root, code in ((installed, _FORUM), (here, impostor)):
        (root / "shadowed").mkdir(parents=True)
        (root / "shadowed" / "__init__.py").write_text("")
        (root / "shadowed" / "forum.py").write_text(code)
    monkeypatch.chdir(here)
    monkeypatch.syspath_prepend(str(installed))
    monkeypatch.setenv("SOCIALREAPER_PLATFORMS", "shadowed.forum")
    try:
        status, out, err = _run("platforms")
    finally:
        for name in [name for name in sys.modules if name.split(".")[0] == "shadowed"]:
            del sys.modules[name]
    assert status == 0, err
    assert "forum" in out.split()
    assert "impostor" not in out.split()


@pytest.mark.usefixtures("mysite")
def test_the_command_line_does_not_read_platforms_to_load_from_dotenv(tmp_path):
    (tmp_path / ".env").write_text("SOCIALREAPER_PLATFORMS=mysite.forum\n")
    status, out, _ = _run("platforms")
    assert status == 0
    assert "forum" not in out.split()
    assert "mysite.forum" not in sys.modules


@pytest.mark.usefixtures("mysite")
@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("mysite.missing", "cannot import mysite.missing"),
        ("json", "json has no client class with a name"),
        ("mysite.forum:Page", "has no client class 'Page'"),
        ("socialreaper.platforms.youtube", "the built-in platforms need no --load"),
        ("", "--load : '' is not a module name; give one such as mytool.forum"),
        (":Forum", "--load :Forum: '' is not a module name"),
        (".forum", "--load .forum: '.forum' is not a module name"),
        ("./forum.py", "'./forum.py' is not a module name"),
        ("mysite/forum.py", "'mysite/forum.py' is not a module name"),
    ],
)
def test_the_command_line_says_what_it_could_not_load(spec, message):
    status, _, err = _run("--load", spec, "platforms")
    assert status == 2
    assert message in err


@pytest.mark.usefixtures("mysite")
def test_a_loaded_platform_is_found_in_any_case(tmp_path):
    code = _FORUM.replace('name = "forum"', 'name = "DevTo"')
    (tmp_path / "mysite" / "dev.py").write_text(code)
    for name in ("DevTo", "devto"):
        status, out, err = _run("--load", "mysite.dev", name, "posts", "--limit", "1")
        assert (status, json.loads(out)) == (0, {"id": "p1"}), err


@pytest.mark.usefixtures("mysite")
def test_two_loaded_platforms_cannot_have_names_that_differ_only_in_case(tmp_path):
    (tmp_path / "mysite" / "loud.py").write_text(_FORUM.replace('name = "forum"', 'name = "Forum"'))
    status, out, err = _run("--load", "mysite.forum:Forum", "--load=mysite.loud:Forum", "platforms")
    assert (status, out) == (2, "")
    assert err == (
        "socialreaper: --load: mysite.forum.Forum and mysite.loud.Forum are called 'forum' and "
        "'Forum', which differ only in case and so are the same platform to the command\n"
    )
    status, _, err = _run("--load", "mysite.forum:Forum", "--load=mysite.loud:Wiki", "platforms")
    assert status == 0, err
    _, _, err = _run("--load", "mysite.forum:Wiki", "--load=mysite.loud:Wiki", "platforms")
    assert "mysite.forum.Wiki and mysite.loud.Wiki are both called 'wiki'" in err


@pytest.mark.usefixtures("mysite")
def test_a_loaded_platform_takes_the_place_of_one_whose_name_differs_only_in_case():
    out = io.StringIO()
    given: dict[str, type[Client]] = {"FORUM": SessionToy, "other": SessionToy}
    assert main(["--load", "mysite.forum:Forum", "platforms"], platforms=given, stdout=out) == 0
    assert [line.split()[0] for line in out.getvalue().splitlines()] == ["other", "forum"]


@pytest.mark.usefixtures("mysite")
def test_loading_leaves_the_import_path_as_it_was():
    before = list(sys.path)
    _run("--load", "mysite.forum", "platforms")
    assert sys.path == before


_UNANNOTATED = """
from socialreaper import Client, Item, Query, Request
from socialreaper.query import Fixed


class Posts(Query[Item]):
    def comments(self):
        return self._each(lambda post: Fixed([{"id": 2}]), Query)

    def ids(self):
        return [post["id"] for post in self]


class Quiet(Client):
    name = "quiet"
    base_url = "https://quiet.test"

    def posts(self) -> Posts:
        return Posts(self, Fixed([{"id": 1}]))

    def top_posts(self):
        return Posts(self, Fixed([{"id": 1}]))

    def newest(self):
        return self.paginate("newest")

    def whoami(self):
        return self.fetch("me")

    def close_all(self) -> None:
        self.paginate("open")

    async def later(self):
        return Posts(self, Fixed([]))
"""


@pytest.fixture
def quiet(mysite, tmp_path):
    (tmp_path / "mysite" / "quiet.py").write_text(_UNANNOTATED)


@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize("line", [(), ("--help",), ("posts", "--help")])
def test_help_names_the_methods_that_look_like_steps_and_are_not_annotated(line):
    status, out, err = _run("--load", "mysite.quiet", "quiet", *line)
    assert (status, "top-posts" in out) == (0, False)
    assert err == (
        "socialreaper: Quiet.newest(), Quiet.top_posts(), Posts.comments() have no return "
        "annotation, so they are not offered as steps. If they return queries, say so, as in "
        "-> Query[Item]\n"
    )


@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize(
    ("line", "method"),
    [
        (("top-posts",), "Quiet.top_posts()"),
        (("top_posts",), "Quiet.top_posts()"),
        (("posts", "comments"), "Posts.comments()"),
        # Named on the line, so it does not matter that it looks like a helper.
        (("whoami",), "Quiet.whoami()"),
        (("nothing",), None),
    ],
)
def test_a_refused_step_that_has_no_annotation_is_explained(line, method):
    status, _, err = _run("--load", "mysite.quiet", "quiet", *line)
    assert status == 2
    explained = f"socialreaper: {method} has no return annotation, so it is not offered as a step."
    assert (explained in err) == (method is not None)
    assert err.count("annotation") == (method is not None)


@pytest.mark.usefixtures("quiet")
def test_a_run_says_nothing_about_methods_without_an_annotation():
    status, out, err = _run("--load", "mysite.quiet", "quiet", "posts")
    assert (status, json.loads(out), err) == (0, {"id": 1}, "")
    status, _, err = _run("--load", "mysite.quiet", "github", "--help")
    assert (status, err) == (0, "")


def test_from_env_reads_a_platforms_own_variables():
    client = SessionToy.from_env(environ={"SOCIALREAPER_SESSIONTOY_COOKIES": "sid=session-0001"})
    assert client._auth.get("sid") == "session-0001"


# -- headers -----------------------------------------------------------------


def test_headers_keep_each_value_of_a_repeated_header():
    headers = Headers(
        [
            ("Set-Cookie", "a=1; Expires=Wed, 21 Oct 2026 07:28:00 GMT"),
            ("set-cookie", "b=2"),
            ("Link", "x"),
        ]
    )
    assert headers["set-cookie"] == "a=1; Expires=Wed, 21 Oct 2026 07:28:00 GMT, b=2"
    assert headers.get_all("SET-COOKIE") == ["a=1; Expires=Wed, 21 Oct 2026 07:28:00 GMT", "b=2"]
    assert headers.get_all("missing") == []
    assert dict(headers.without("set-cookie")) == {"link": "x"}


def test_a_mock_response_can_repeat_a_header():
    response = json_response({}, headers=[("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
    assert response.headers.get_all("set-cookie") == ["a=1", "b=2"]
    assert response.headers["content-type"] == "application/json"
    assert (
        json_response(text="x", headers={"Content-Type": "text/html"}).headers["content-type"]
        == "text/html"
    )


def test_an_observing_auth_sees_responses_only_from_hosts_given_credentials(fetch, caplog):
    seen: list[str] = []

    class Watching(CookieAuth):
        def observe(self, sent, response):
            seen.append(sent.url)
            super().observe(sent, response)

    caplog.set_level(logging.DEBUG, logger="socialreaper")
    transport = MockTransport(
        lambda request: json_response({"ok": True}, headers=[("Set-Cookie", "sid=wxyz9876")])
    )
    client = Toy(transport=transport)
    client._auth = Watching("start=abcd1234")
    fetch(client, "posts")
    fetch(client, "https://elsewhere.test/x")
    assert seen == ["https://toy.test/api/posts"]
    assert client._auth.get("sid") == "wxyz9876"
    assert "wxyz9876" not in caplog.text
    assert "abcd1234" not in caplog.text


def test_responses_from_follow_hold_the_request_without_credentials():
    client = Toy(transport=MockTransport([json_response({}, headers=[("Set-Cookie", "a=1")])]))
    client._auth = CookieAuth("sid=abcd")
    steps = client._follow(Request.get("https://toy.test/api/posts"))
    send = next(steps)
    assert send.request.headers["Cookie"] == "sid=abcd"
    with pytest.raises(StopIteration) as stop:
        steps.send(Response(200, Headers([("Set-Cookie", "a=1")]), b"{}", send.request))
    response = stop.value.value
    assert "Cookie" not in response.request.headers
    assert response.headers.get_all("set-cookie") == []
    assert client._auth.get("a") == "1"


def test_fixed_nodes_still_work_with_cookie_auth(collect):
    client, _ = session_toy()
    users = Users(client, Fixed([{"id": "u1"}]))
    assert len(collect(users.posts(limit=1))) == 1


# -- blocking work -------------------------------------------------------------


def test_an_auth_can_run_blocking_work_without_holding_up_the_event_loop():
    import threading
    import time

    started = threading.Event()

    class Slow(CookieAuth):
        def ready(self, now):
            return "sid" in self

        def acquire(self, client):
            def blocking():
                started.set()
                time.sleep(0.2)
                return threading.current_thread().name

            thread = yield Call(blocking, "starting a session")
            self.set("sid", f"made-{len(thread)}")

    client = Toy(transport=MockTransport(lambda request: json_response({"items": []})))
    client._auth = Slow()
    ticks = 0

    async def tick():
        nonlocal ticks
        started.wait(1)
        while not client._auth.ready(0):
            ticks += 1
            await asyncio.sleep(0.01)

    async def main():
        await asyncio.gather(client.afetch("posts"), tick())

    asyncio.run(main())
    assert ticks > 5
    assert client._transport.requests[0].headers["Cookie"].startswith("sid=made-")


def test_an_exception_from_blocking_work_is_raised_where_it_was_yielded(fetch):
    class Failing(CookieAuth):
        def ready(self, now):
            return False

        def acquire(self, client):
            def blocking():
                raise OSError("no browser")

            try:
                yield Call(blocking)
            except OSError as exc:
                raise ConfigurationError(f"could not start a session: {exc}") from exc

    client = Toy(transport=MockTransport(lambda request: json_response({"items": []})))
    client._auth = Failing()
    with pytest.raises(ConfigurationError, match="no browser"):
        fetch(client, "posts")


def test_blocking_work_that_raises_stop_iteration_fails_instead_of_hanging():
    class Missing(CookieAuth):
        def ready(self, now):
            return False

        def acquire(self, client):
            yield Call(lambda: next(cookie for cookie in () if cookie == "sid"))

    client = Toy(transport=MockTransport(lambda request: json_response({"items": []})))
    client._auth = Missing()
    with pytest.raises(RuntimeError, match="StopIteration"):
        client.fetch("posts")

    async def fetch():
        return await asyncio.wait_for(client.afetch("posts"), 5)

    with pytest.raises(RuntimeError, match="StopIteration"):
        asyncio.run(fetch())


def test_a_custom_flow_can_run_blocking_work(collect):
    client = Toy(transport=MockTransport([]))

    def run():
        value = yield Call(lambda: 21 * 2)
        yield {"value": value}

    assert collect(Query(client, Custom(run))) == [{"value": 42}]


@dataclass(frozen=True)
class _Thread(Node[Item]):
    """A step of its own: pages that each link to more, read breadth first."""

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        if state is not None and state.get("done"):
            return None
        pages = list(state["pages"]) if state else ["https://toy.test/api/thread"]
        given = state["given"] if state else 0
        while pages:
            response = yield from client._exchange(Request.get(pages[0]))
            comments = response.need("comments")
            later = pages[1:] + response.need("more")
            for index in range(given, len(comments)):
                if index + 1 < len(comments):
                    after: State = {"pages": pages, "given": index + 1}
                else:
                    after = {"pages": later, "given": 0} if later else DONE
                yield Emit(comments[index], after)
            pages, given = later, 0
        return None


_THREAD = {
    "thread": {"comments": [1, 2], "more": ["https://toy.test/api/a", "https://toy.test/api/b"]},
    "a": {"comments": [3], "more": ["https://toy.test/api/c"]},
    "b": {"comments": [4, 5], "more": []},
    "c": {"comments": [6], "more": []},
}


def _thread_client() -> Toy:
    def site(request: Request) -> Response:
        return json_response(_THREAD[request.url.rsplit("/", 1)[-1]])

    client = Toy(transport=MockTransport(site))
    instant(client)
    return client


def test_a_step_of_its_own_resumes_from_any_item_without_repeats(collect):
    client = _thread_client()
    query = Query(client, _Thread())
    assert collect(query) == [1, 2, 3, 4, 5, 6]
    for stop in range(1, 6):
        iterator = iter(query)
        head = [next(iterator) for _ in range(stop)]
        checkpoint = json.loads(json.dumps(iterator.checkpoint))
        iterator.close()
        assert head + collect(query.resume(checkpoint)) == [1, 2, 3, 4, 5, 6]


def test_a_step_of_its_own_continues_past_its_limit(collect):
    client = _thread_client()
    iterator = iter(Query(client, Limited(_Thread(), 3)))
    assert list(iterator) == [1, 2, 3]
    query = Query(client, Limited(_Thread(), 5))
    assert collect(query.resume(iterator.checkpoint)) == [4, 5]


def test_a_step_of_its_own_counts_its_limit_over_every_run(tmp_path, collect):
    client = _thread_client()

    def threads() -> Query[Item]:
        node = Nested(Fixed(["x", "y"]), lambda _: Limited(_Thread(), 4))
        return Query(client, node)

    assert collect(threads()) == [1, 2, 3, 4] * 2
    for stop in range(1, 8):
        iterator = iter(threads())
        head = [next(iterator) for _ in range(stop)]
        checkpoint = json.loads(json.dumps(iterator.checkpoint))
        iterator.close()
        assert head + collect(threads().resume(checkpoint)) == [1, 2, 3, 4] * 2
    path = tmp_path / "thread.checkpoint"
    assert collect(threads().resumable(path)) == [1, 2, 3, 4] * 2
    assert collect(threads().resumable(path)) == []


class _Wrapped(Query[Item]):
    """Posts whose id is inside another object."""

    def comments(self) -> Query[Item]:
        client = self._client
        return self._each(
            lambda post: Paged(Request.get("comments", post_id=self._key(post)), client._page),
            Query,
        )

    def linked(self) -> Query[Item]:
        client = self._client
        return self._each(lambda post: Paged(Request.get(post["link"]), client._page), Query)


def test_a_step_that_needs_an_id_the_items_lack_fails_before_its_request(collect):
    def site(request: Request) -> Response:
        if request.url.endswith("/posts"):
            items = [{"post": {"id": 1}, "link": "a"}, {"post": {"id": 2}, "link": "b"}]
        else:
            items = [{"of": request.url.rsplit("/", 1)[-1], **request.params}]
        return json_response({"items": items})

    client = Toy(transport=MockTransport(site))
    instant(client)
    node = Paged(Request.get("posts"), client._page)
    with pytest.raises(SchemaError, match="toy: an item of _Wrapped has no id"):
        collect(_Wrapped(client, node).comments())
    assert len(client._transport.requests) == 1

    # A step that finds its way without the id works, and resumes.
    query = _Wrapped(client, node).linked()
    assert collect(query) == [{"of": "a"}, {"of": "b"}]
    iterator = iter(query)
    next(iterator)
    assert collect(query.resume(iterator.checkpoint)) == [{"of": "b"}]

    class Keyed(_Wrapped):
        def _key(self, item: Item) -> object:
            return item["post"]["id"]

    comments = collect(Keyed(client, node).comments())
    assert comments == [{"of": "comments", "post_id": "1"}, {"of": "comments", "post_id": "2"}]


class _Commented:
    """A step that two query classes share."""

    def comments(self, *, sort: str = "new", **params: object) -> Query[Item]:
        client = self._client
        return self._each(
            lambda post: Paged(
                Request.get(f"posts/{post['id']}/comments", sort=sort, **params), client._page
            ),
            Query,
        )


class _MixedPosts(_Commented, Query[Item]):
    pass


def test_a_step_from_a_mixin_tells_queries_apart(tmp_path):
    client, _, _ = toy(ToyServer(posts=2, comments=3))
    posts = _MixedPosts(client, client.posts()._node)
    posts._steps = client.posts()._steps
    path = tmp_path / "comments.checkpoint"
    iterator = iter(posts.comments(sort="new").resumable(path))
    for _ in range(3):
        next(iterator)
    iterator.save_checkpoint()
    with pytest.raises(ConfigurationError, match="a different query"):
        posts.comments(sort="top").resumable(path).collect()
    assert len(posts.comments(sort="new").resumable(path).collect()) == 3
    with pytest.raises(ConfigurationError, match="a different query"):
        posts.comments(sort="new", page_size=2).resumable(path).collect()


_OWN_CLASS = """
from socialreaper import Client, Item, Query
from socialreaper.query import Fixed


class Replies(Query[Item]):
    def replies(self, *, limit: int | None = None) -> Replies:
        return self._each(lambda item: Fixed([{"id": f"{item['id']}.1"}]), Replies)

    def authors(self, *, since: str | None = None, **params: object) -> Authors:
        return self._each(lambda item: Fixed([{"id": f"by {item['id']}"}]), Authors)


class Authors(Query[Item]):
    pass


class Threads(Client):
    name = "own"
    base_url = "https://own.test"

    def thread(self, id: str, /) -> Replies:
        return Replies(self, Fixed([{"id": id}]))

    def same(self) -> Threads:
        return self
"""


@pytest.mark.skipif(sys.version_info < (3, 14), reason="such a class cannot be made before 3.14")
def test_a_step_can_return_its_own_class_without_quotes(collect, monkeypatch):
    module = types.ModuleType("own")
    monkeypatch.setitem(sys.modules, "own", module)
    # Without this file's __future__ import, which would make every annotation a string.
    exec(compile(_OWN_CLASS, "own.py", "exec", dont_inherit=True), vars(module))  # noqa: S102
    client = module.Threads()
    query = client.same().thread("a").replies().replies(limit=1).authors(lang="x")
    assert collect(query) == [{"id": "by a.1.1"}]
    assert query._steps == (
        ("thread", {}, ["a"]),
        ("replies", {}),
        ("replies", {"limit": True}),
        ("authors", {"lang": "x"}),
    )
    out = io.StringIO()
    status = main(["own", "thread", "a", "replies"], platforms={"own": module.Threads}, stdout=out)
    assert status == 0
    assert json.loads(out.getvalue()) == {"id": "a.1"}


_UNRESOLVED = """
from typing import TYPE_CHECKING

from socialreaper import Client, Query
from socialreaper.query import Fixed, Limited

if TYPE_CHECKING:
    from nowhere import Region


class Unresolved(Client):
    name = "unresolved"
    base_url = "https://unresolved.test"

    def posts(self, *, region: Region = None, limit: int | None = None) -> Query:
        return Query(self, Limited(Fixed([{"id": 1}, {"id": 2}]), limit))
"""


@pytest.mark.skipif(sys.version_info < (3, 14), reason="such a class cannot be made before 3.14")
def test_a_step_can_name_a_type_that_only_a_type_checker_imports(collect, monkeypatch):
    module = types.ModuleType("unresolved")
    monkeypatch.setitem(sys.modules, "unresolved", module)
    exec(compile(_UNRESOLVED, "unresolved.py", "exec", dont_inherit=True), vars(module))  # noqa: S102
    client = module.Unresolved()
    assert collect(client.posts(limit=1)) == [{"id": 1}]
    with pytest.raises(ConfigurationError, match="limit must be a whole number"):
        client.posts(limit="1")


_HALF_KNOWN = """
from collections.abc import Iterable
from typing import TYPE_CHECKING, Literal

from socialreaper import Client, Item, Query
from socialreaper.query import Fixed, Limited

if TYPE_CHECKING:
    from nowhere import Rate, Region


class Posts(Query[Item]):
    def tagged(
        self, *tags: Region, near: Region | None = None, loud: bool | None = None
    ) -> Posts:
        return self._each(lambda post: Fixed([{**post, "tags": tags, "near": near, "loud": loud}]), Posts)


class HalfKnown(Client):
    name = "halfknown"
    base_url = "https://halfknown.test"
    env = ("key", "rate")

    def __init__(self, key: str, rate: Rate | None = None, *, sandbox: bool = False) -> None:
        super().__init__()
        self.got = {"key": key, "rate": rate, "sandbox": sandbox}

    def posts(
        self,
        ids: str | Iterable[str],
        *,
        region: Region | None = None,
        sort: Literal["new", "top"] = "new",
        exact: bool = False,
        limit: int | None = None,
    ) -> Posts:
        \"\"\"Posts by id.\"\"\"
        item = {**self.got, "ids": ids, "region": region, "sort": sort, "exact": exact, "limit": limit}
        return Posts(self, Limited(Fixed([item]), limit))
"""


@pytest.fixture(
    params=[
        "from __future__ import annotations",
        pytest.param(
            "",
            marks=pytest.mark.skipif(
                sys.version_info < (3, 14), reason="such a class cannot be made before 3.14"
            ),
        ),
    ]
)
def half_known(request, monkeypatch):
    """A client with annotations that name what only a type checker imports."""
    module = types.ModuleType("halfknown")
    monkeypatch.setitem(sys.modules, "halfknown", module)
    code = compile(request.param + _HALF_KNOWN, "halfknown.py", "exec", dont_inherit=True)
    exec(code, vars(module))  # noqa: S102
    return module.HalfKnown


def test_from_env_reads_a_client_whose_types_only_a_type_checker_knows(half_known):
    client = half_known.from_env(
        environ={"SOCIALREAPER_HALFKNOWN_KEY": "k", "SOCIALREAPER_HALFKNOWN_RATE": "2"}
    )
    assert client.got == {"key": "k", "rate": "2", "sandbox": False}
    # Only the argument without a default is required.
    with pytest.raises(ConfigurationError, match="needs SOCIALREAPER_HALFKNOWN_KEY to be set"):
        half_known.from_env(environ={})


def test_the_command_reads_a_client_whose_types_only_a_type_checker_knows(half_known, monkeypatch):
    monkeypatch.setenv("SOCIALREAPER_HALFKNOWN_KEY", "k")

    def command(line: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        words = ["halfknown", *line.split()]
        status = main(words, platforms={"halfknown": half_known}, stdout=out, stderr=err)
        return status, out.getvalue(), err.getvalue()

    status, out, err = command(
        "--rate 2 --sandbox posts 1 2 --region eu --sort top --exact --limit 5 tagged a b --no-loud"
    )
    assert status == 0, err
    assert json.loads(out) == {
        "key": "k",
        "rate": "2",
        "sandbox": True,
        "ids": ["1", "2"],
        "region": "eu",
        "sort": "top",
        "exact": True,
        "limit": 5,
        "tags": ["a", "b"],
        "near": None,
        "loud": False,
    }
    for line, message in (
        ("posts 1 --sort old", "--sort is one of new, top, not 'old'"),
        ("posts 1 --limit x", "--limit needs a whole number, not 'x'"),
        ("posts 1 --limit 1 --limit 2", "--limit takes one value"),
        ("--near x posts 1 tagged", "it is an option of tagged"),
    ):
        status, _, err = command(line)
        assert status == 2
        assert message in err
    assert "--rate RATE" in command("--help")[1]
    _, out, _ = command("posts --help")
    assert "usage: ... posts IDS ... [options]" in out
    assert "One of new, top." in out
    assert re.search(r"^  --exact$", out, re.MULTILINE)
    assert "--loud, --no-loud" in command("posts 1 tagged --help")[1]


_TYPED = """
from typing import Annotated, Optional, Union

from socialreaper import Client, Item, Query
from socialreaper.query import Fixed
from socialreaper.util import When

Switch = bool
Size = Union[int, None]


class Typed(Client):
    name = "typed"
    base_url = "https://typed.test"

    def __init__(self, *, sandbox: Optional[bool] = None) -> None:
        super().__init__()
        self.sandbox = sandbox

    def posts(
        self,
        *,
        loud: bool,
        quiet: Annotated[Switch, "a note"],
        n: Optional[int] = 3,
        size: Size = 3,
        since: When = None,
    ) -> Query[Item]:
        given = {"loud": loud, "quiet": quiet, "n": n, "size": size, "since": since}
        return Query(self, Fixed([{"sandbox": self.sandbox, **given}]))
"""


@pytest.mark.parametrize("start", ["from __future__ import annotations", ""])
def test_the_command_reads_types_with_and_without_the_future_import(start, monkeypatch):
    module = types.ModuleType("typed")
    monkeypatch.setitem(sys.modules, "typed", module)
    exec(compile(start + _TYPED, "typed.py", "exec", dont_inherit=True), vars(module))  # noqa: S102

    def command(line: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        status = main(line.split(), platforms={"typed": module.Typed}, stdout=out, stderr=err)
        return status, out.getvalue(), err.getvalue()

    status, out, err = command(
        "typed --sandbox posts --loud --no-quiet --n none --size None --since 20260101"
    )
    assert status == 0, err
    assert json.loads(out) == {
        "sandbox": True,
        "loud": True,
        "quiet": False,
        "n": None,
        "size": None,
        "since": "20260101",
    }
    for line, message in (
        ("posts --quiet", "posts needs a value for --loud"),
        ("posts --quiet --loud=maybe", "--loud is true or false, not 'maybe'"),
        ("posts --quiet --loud --n x", "--n needs a whole number, not 'x'"),
        ("posts --quiet --loud --n 1 --n 2", "--n takes one value"),
        ("--sandbox=maybe posts", "--sandbox is true or false, not 'maybe'"),
    ):
        status, _, err = command(f"typed {line}")
        assert status == 2
        assert message in err
    assert re.search(r"^  --sandbox$", command("typed --help")[1], re.MULTILINE)
    out = command("typed posts --help")[1]
    assert re.search(r"^  --loud +Required.$", out, re.MULTILINE)
    assert re.search(r"^  --n N +Default: 3.$", out, re.MULTILINE)


@pytest.mark.parametrize("start", ["from __future__ import annotations", ""])
@pytest.mark.parametrize("returned", ["Threads", "toy.Posts"])
def test_a_step_can_return_a_query_class_that_has_another_name_in_its_module(
    start, returned, monkeypatch
):
    text = f"""{start}
import {Toy.__module__} as toy
from {Toy.__module__} import Posts as Threads


class Forum(toy.Toy):
    def threads(self) -> {returned}:
        return self.posts()
"""
    module = types.ModuleType("forum")
    monkeypatch.setitem(sys.modules, "forum", module)
    exec(compile(text, "forum.py", "exec", dont_inherit=True), vars(module))  # noqa: S102
    out, err = io.StringIO(), io.StringIO()
    words = ["toy", "threads", "comments", "--help"]
    status = main(words, platforms={"toy": module.Forum}, stdout=out, stderr=err)
    assert status == 0, err.getvalue()
    assert out.getvalue().startswith("usage: ... comments ")


def test_flow_and_state_are_public_and_work_at_run_time():
    import socialreaper.query as query

    assert {"Flow", "State"} <= set(query.__all__)
    assert Flow[Item].__args__[2] == State | None


# -- what the guide says of platforms of one's own -------------------------------


GUIDE = Path(__file__).parents[1] / "docs" / "guide" / "own-platforms.md"


def test_the_guide_promises_only_names_that_exist():
    import socialreaper
    import socialreaper.http as http
    import socialreaper.query as query

    text = GUIDE.read_text(encoding="utf-8")
    section = text.partition("## What you can override and call\n")[2].partition("\n### ")[0]
    client, _, rest = section.partition("Call on a query:")
    hooks = set(re.findall(r"`(_\w+)\(", client))
    assert {"_page", "_error", "_source", "_exchange", "_failure", "_until"} <= hooks
    assert [name for name in hooks - {"_key"} if not hasattr(Client, name)] == []
    assert {"_key", "_each", "_look_up"} <= set(dir(Query))
    attributes = client.partition("Set on the class:")[2].partition("Override on the client:")[0]
    named = re.findall(r"`([a-z_]+)`", attributes)
    assert len(named) == 8
    assert [name for name in named if name not in vars(Client)] == []

    _, own, effects, *_ = re.split(r"^- ", rest.partition("- everything in")[2], flags=re.MULTILINE)
    classes = re.findall(r"`([A-Z]\w+)`", own)
    assert len(classes) == 17
    assert [name for name in classes if name not in query.__all__] == []
    assert re.findall(r"`([A-Z]\w+)`", effects) == ["Call", "Effect"]
    assert {"Call", "Effect"} <= set(http.__all__)
    assert {"RateLimit", "Request", "Response"} <= set(socialreaper.__all__)


class Board(Client):
    """The client that the guide builds up, for software that many sites run."""

    name = "board"

    def __init__(self, host: str, board: str = "news", **options: Unpack[ClientOptions]) -> None:
        options.setdefault("base_url", f"https://{host}/api")
        self.board = board
        super().__init__(**options)

    def _prepare(self, request: Request) -> Request:
        request = super()._prepare(request)
        return request.replace(params={"board": self.board, **request.params})

    def _source(self) -> str:
        return f"{super()._source()}?board={self.board}"

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        cursor = body.get("next")
        following = response.request.with_params(cursor=cursor) if cursor else None
        return Page(body["items"], following)

    def _error(self, response: Response) -> ApiError | None:
        body = response.json_or_none()
        if isinstance(body, dict) and body.get("code") == "slow_down":
            return self._failure(response, RateLimitError, retry_after=body["seconds"])
        return super()._error(response)

    def _rate_limit(self, response: Response) -> RateLimit | None:
        left = response.headers.get("x-ratelimit-remaining")
        if left is None:
            return None
        reset = self._until(response.headers.get("x-ratelimit-reset"))
        return RateLimit(remaining=int(left), reset_after=reset)

    def posts(self) -> Query[Item]:
        return Query(self, Paged(Request.get("posts"), self._page))


def board(name: str = "news", **options: Any) -> tuple[Board, MockTransport]:
    def site(request: Request) -> Response:
        number = int(request.params.get("cursor", 1))
        post = {"id": f"{request.params['board']}{number}"}
        return json_response({"items": [post], "next": number + 1 if number < 3 else None})

    transport = MockTransport(site)
    client = Board("forum.example", name, transport=transport, **options)
    instant(client)
    return client, transport


def test_a_default_of_the_client_gives_way_to_the_caller_and_stays_out_of_checkpoints(collect):
    client, transport = board()
    assert client.fetch("posts", params={"board": "chess"})["items"] == [{"id": "chess1"}]
    assert transport.requests[0].url == "https://forum.example/api/posts"
    iterator = iter(client.posts())
    assert next(iterator) == {"id": "news1"}
    assert iterator.checkpoint is not None
    assert iterator.checkpoint["request"]["params"] == {"cursor": "2"}
    # A default that has changed by the next run is used from there on.
    later = board("chess")[0].posts().resume(iterator.checkpoint)
    assert collect(later) == [{"id": "chess2"}, {"id": "chess3"}]


def test_source_keeps_the_checkpoint_of_one_setting_from_another(tmp_path):
    progress = tmp_path / "progress.json"
    assert len(board()[0].posts().resumable(progress).collect()) == 3
    with pytest.raises(ConfigurationError, match="checkpoint of a different query"):
        board("chess")[0].posts().resumable(progress).collect()
    assert board()[0].posts().resumable(progress).collect() == []


def test_the_address_can_be_an_argument_and_still_an_option():
    assert Board("a.example")._base_url == "https://a.example/api"
    assert Board("a.example", base_url="https://b.example")._base_url == "https://b.example"


def test_a_wait_from_the_body_and_a_limit_from_the_headers():
    answers = [
        json_response({"code": "slow_down", "seconds": 40}, 400),
        json_response({"items": []}, headers={"X-RateLimit-Remaining": "7"}),
    ]
    client = Board("forum.example", transport=MockTransport(answers), max_wait=30)
    instant(client)
    with pytest.raises(RateLimitError) as caught:
        client.posts().collect()
    assert caught.value.retry_after == 40
    client = Board("forum.example", transport=MockTransport(answers), max_wait=60)
    instant(client)
    assert client.posts().collect() == []
    assert client.stats.remaining == 7
