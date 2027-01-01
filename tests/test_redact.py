"""The credentials that a client holds stay where they belong.

``WAYS`` has every way to give a client a credential, and the tests here go over all of them:
credentials go to no other host, whoever puts them into the request, and show in no text and in
no file. A new way goes into ``WAYS``, and a new place where text leaves the library into
``PLACES``.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import pickle
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, quote, unquote

import httpx2
import pytest

from socialreaper import (
    BadRequestError,
    Client,
    ConfigurationError,
    Item,
    NetworkError,
    NotFoundError,
    Request,
    Response,
    ResponseError,
    cli,
)
from socialreaper.auth import (
    Auth,
    BasicAuth,
    BearerAuth,
    ClientCredentialsAuth,
    CookieAuth,
    HeaderAuth,
    QueryAuth,
)
from socialreaper.platforms import all_platforms
from socialreaper.query import Fixed, Limited, Page, Paged, Query
from socialreaper.retry import Retry
from socialreaper.testing import (
    Cassette,
    MockTransport,
    RecordingTransport,
    Scrubber,
    instant,
    json_response,
)
from socialreaper.tools import download
from socialreaper.transport import AsyncHttpxTransport, HttpxTransport

from .test_client import Answer, serve

SECRET = "s3cret/Pass+1"
RENEWED = "n3w/Pass+2"
ENCODED = quote(SECRET, safe="")

#: Every way to give a client a credential. The API sees each at its own host.
WAYS: dict[str, Callable[[], Auth]] = {
    "BearerAuth": lambda: BearerAuth(SECRET),
    "HeaderAuth": lambda: HeaderAuth("X-App", SECRET),
    "QueryAuth": lambda: QueryAuth("app_key", SECRET),
    "BasicAuth": lambda: BasicAuth("me", SECRET),
    "BasicAuth with a key alone": lambda: BasicAuth(SECRET),
    "CookieAuth": lambda: CookieAuth({"session": SECRET}),
    "ClientCredentialsAuth": lambda: ClientCredentialsAuth(
        "https://id.test/token", "s3cret-id", SECRET
    ),
}


class Repeats(Client):
    """Gives one page and then an error. Its API puts what the client holds into both."""

    base_url = "https://listed.test"
    name = "repeats"

    def __init__(self, auth: Auth, following: str = "", **options: Any) -> None:
        self.seen: list[httpx2.Request] = []
        self.following = following
        self.cassette = Cassette("unused")
        inner = HttpxTransport(httpx2.Client(transport=httpx2.MockTransport(self.answer)))
        recording = RecordingTransport(inner, self.cassette, Scrubber(more=auth.secrets))
        super().__init__(auth, transport=recording, retry=Retry(attempts=0), **options)

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        if request.url.host == "id.test":
            return httpx2.Response(
                200, json={"access_token": f"token/{SECRET}", "expires_in": 9999}
            )
        if request.url.path == "/start":
            return httpx2.Response(307, headers={"Location": self.following})
        held = " or ".join(
            [*self._auth.secrets(), *(quote(s, safe="") for s in self._auth.secrets())]
        )
        headers = {"X-Echo": held, "Link": f"<{request.url}>; rel=self"}
        if "page" in request.url.params:
            error = {"message": f"page 2 is not for {held}", "code": SECRET}
            return httpx2.Response(400, json={"error": error}, headers=headers)
        following = self.following or str(
            request.url.copy_merge_params({"page": 2, "q": f"by {SECRET}"})
        )
        return httpx2.Response(200, json={"items": [{"id": 1}], "next": following}, headers=headers)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        following = Request.from_url(body["next"])
        request = response.request.replace(url=following.url, params=following.params)
        return Page(body["items"], request)


def sent(request: httpx2.Request) -> str:
    """All of a request, without its encoding."""
    text = " ".join([str(request.url), str(dict(request.headers)), request.content.decode()])
    return unquote(unquote(text))


def shows_none(text: str) -> bool:
    """Whether a text has no credential in it, neither as it is, nor encoded, nor a part of one."""
    basic = [BasicAuth(*given).value[:12] for given in [("me", SECRET), (SECRET,)]]
    return not any(part in text for part in ("s3cret", "Pass", *basic))


@pytest.mark.parametrize("arrives", ["request", "next link", "redirect"])
@pytest.mark.parametrize(
    "url", ["https://other.test/x", "http://listed.test/x", "https://listed.test:8443/x"]
)
@pytest.mark.parametrize("way", WAYS)
def test_a_credential_goes_to_no_other_host(way, url, arrives):
    client = Repeats(WAYS[way]())
    client.fetch("first")
    held = client._auth.secrets()
    # An API can repeat a key as it is, inside a text, or in a URL with parameters of its own.
    given = {f"a{at}": secret for at, secret in enumerate(held)}
    given |= {f"b{at}": f"by {secret}" for at, secret in enumerate(held)}
    given |= {
        f"c{at}": f"https://listed.test/y?key={quote(secret, safe='')}"
        for at, secret in enumerate(held)
    }
    given["q"] = "cats"
    client.following = str(httpx2.URL(url, params=given))
    headers = {
        "Accept": "a/b",
        "Accept-Language": "en",
        "Content-Type": "c/d",
        "User-Agent": "me",
        "X-Mine": "1",
    }
    if arrives == "request":
        body = {"json": {"deep": [given]}} if way == "BearerAuth" else {"data": given}
        client.send(Request("POST", url, given, headers, **body))
    elif arrives == "redirect":
        client.fetch("start", headers=headers)
    else:
        items = iter(client.paginate("list", headers=headers))
        assert [next(items), next(items)] == [{"id": 1}] * 2
    *_, before, last = client.seen
    assert not shows_none(sent(before))
    assert str(last.url) == f"{url}?q=cats"
    assert shows_none(sent(last))
    assert last.headers["User-Agent"] == "me"
    if arrives != "request":
        added = {"host", "accept-encoding", "connection"}
        assert set(last.headers) - added == {
            "accept",
            "accept-language",
            "content-type",
            "user-agent",
        }
    elif way == "BearerAuth":
        assert json.loads(last.content) == {"deep": [{"q": "cats"}]}
    else:
        assert parse_qs(last.content.decode()) == {"q": ["cats"]}


@pytest.mark.parametrize("name", [name for name, cls in all_platforms().items() if cls.env])
def test_a_built_in_client_holds_every_credential_that_it_sends(name):
    cls = all_platforms()[name]
    # A client with an app's secret gets its token by itself.
    app = "client_secret" in cls.env
    for left_out in (
        ({"session", "access_token"}, {"session", "client_secret"}) if app else ({"session"},)
    ):
        given = {field: f"{field}-s3cret" for field in cls.env if field not in left_out}
        if "instance_url" in given:
            given["instance_url"] = "listed.test"
        client = cls(**given)
        held = client._auth.secrets()
        # An address, the name of an account, and an id that goes with no request of its own.
        no_secrets = {"instance_url", "identifier", *(() if name == "twitch" else ["client_id"])}
        assert {given[field] for field in given.keys() - no_secrets} <= {*held}
        for path in ("x", "refresh_access_token"):
            plain = client._prepare(Request.get(path))
            sent = client._auth.apply(plain)
            for before, after in ((plain.params, sent.params), (plain.headers, sent.headers)):
                added = {str(after[part]) for part in after.keys() - before.keys()}
                assert {value.removeprefix("Bearer ") for value in added} <= {*held, "None"}


class Run:
    """A query that stopped at an error on its second page."""

    def __init__(self, auth: Auth, folder: Any, log: Any) -> None:
        self.client = client = Repeats(auth)
        self.file = folder / "run.checkpoint"
        # The caller gives what the client holds as well.
        given = {"params": {"q": SECRET}, "headers": {"X-Mine": SECRET}, "json": {"q": [SECRET]}}
        self.request = Request("POST", "x", **given)
        query = Query(client, Limited(Paged(self.request, client._page), None))
        iterator = iter(query.resumable(self.file, every=0))
        assert next(iterator) == {"id": 1}
        iterator.save_checkpoint()
        self.first = self.file.read_text()
        self.checkpoint = iterator.checkpoint
        with pytest.raises(BadRequestError) as caught:
            next(iterator)
        self.error = caught.value
        # A parent with the credential in its id, which fails with the error above.
        failing = self.request.with_params(page=2)
        parents = Query(client, Fixed([{"id": f"of {ENCODED}"}]))
        children = parents._each(lambda _: Paged(failing, client._page), Query)
        iterator = iter(children.skip_errors(BadRequestError).resumable(folder / "skipped"))
        assert list(iterator) == []
        self.skipped = f"{iterator.first_skipped} {(folder / 'skipped').read_text()}"
        full = Page([], capped=f"more is at {ENCODED}")
        assert Query(client, Paged(self.request, lambda _: full)).collect() == []
        self.log = log
        client.cassette.path = folder / "cassette.json"
        client.cassette.save()

    def logged(self, name: str) -> str:
        return "\n".join(r.getMessage() for r in self.log.records if r.name == name)


#: What each place has to show of a run, so that no test passes on an empty text.
PLACES: dict[str, tuple[str, Callable[[Run], str]]] = {
    "describe": ("POST ", lambda run: run.error.request.describe()),
    "repr of the request": ("'X-Mine'", lambda run: repr(run.error.request)),
    "repr of the response": ("'x-echo'", lambda run: repr(run.error.response)),
    "repr of the headers": ("'x-echo'", lambda run: repr(run.error.response.headers)),
    "error": ("page 2 is not for REDACTED or REDACTED", lambda run: str(run.error)),
    "repr of the error": ("page 2", lambda run: f"{run.error!r} {run.error.args}"),
    "code of the error": ("REDACTED", lambda run: str(run.error.code)),
    "error after a pickle": ("page 2", lambda run: str(pickle.loads(pickle.dumps(run.error)))),  # noqa: S301
    "log of socialreaper": ("repeats: POST ", lambda run: run.logged("socialreaper")),
    "log of a platform's cap": ("more is at", lambda run: run.logged("socialreaper")),
    "log of a skipped parent": ("skipping after", lambda run: run.logged("socialreaper")),
    "skipped parents": ("page 2 is not for REDACTED", lambda run: run.skipped),
    "log of httpx2": ('"HTTP/1.1 400', lambda run: run.logged("httpx2")),
    "checkpoint": ('"page": "2"', lambda run: json.dumps(run.checkpoint)),
    "checkpoint of the error": ('"page": "2"', lambda run: json.dumps(run.error.checkpoint)),
    "file of resumable()": ('"page": "2"', lambda run: run.first + run.file.read_text()),
    "cassette": ('"page": "2"', lambda run: run.client.cassette.path.read_text()),
}


@pytest.mark.parametrize("way", WAYS)
def test_a_credential_shows_in_no_place(tmp_path, caplog, way):
    caplog.set_level(logging.DEBUG)
    run = Run(WAYS[way](), tmp_path, caplog)
    assert not shows_none(sent(run.client.seen[-1]))
    for place, (marker, text) in PLACES.items():
        assert marker in text(run), place
        assert shows_none(text(run)), place


#: URLs with a password. By the rules for URLs the host ends before the password does in the
#: last four, so the start of the password is the port.
WITH_PASSWORDS = [
    "https://me:s3cret@listed.test/x",
    "https://s3cret@listed.test/x",
    "https://me:s3c%2Fret@listed.test/x?page=2",
    "HTTPS://me:s3cret@listed.test/x",
    "//me:s3cret@listed.test/x",
    "https://me:s3cret@[::1]:8443/x",
    "https://me:s3c/ret@listed.test/x",
    "https://me:s3c?ret@listed.test/x",
    "https://me:s3c#ret@listed.test/x",
    "https://me:123456/ret@listed.test/x",
]


@pytest.mark.parametrize("url", WITH_PASSWORDS)
def test_a_url_with_a_password_is_refused_without_showing_it(tmp_path, fetch, caplog, url):
    caplog.set_level(logging.DEBUG)
    client, file = Listed(), tmp_path / "list.checkpoint"
    problem = r"(is malformed|has a user name or a password in it; use BasicAuth\(.*\) instead)$"

    def refused(kind: type[Exception], what: str, call: Any, *args: Any, **options: Any) -> None:
        with pytest.raises(kind, match=f"^{what} {problem}" if kind is ConfigurationError else ""):
            call(*args, **options)

    refused(ConfigurationError, "the URL", fetch, client, url)
    refused(ConfigurationError, "the URL", client.paginate, url)
    refused(ConfigurationError, "the URL", download, url, tmp_path / "file")
    refused(ConfigurationError, "base_url", Listed, base_url=url)
    assert client.requests == []

    client.link = url
    items = iter(client.paginate("x").resumable(file, every=0))
    assert [next(items)["id"], next(items)["id"]] == [0, 1]
    with pytest.raises(ResponseError) as caught:
        next(items)
    assert "the URL of the next page " in str(caught.value)
    texts = [str(caught.value), repr(caught.value.request), caplog.text, file.read_text()]
    for text in texts:
        assert not any(part in text for part in ("me:", "s3c", "ret@", "123456")), text
    # The next run asks for the same page again.
    client.link = None
    assert ids(client.paginate("x").resumable(file)) == [2, 3, 4, 5, 6, 7]


def test_a_download_is_not_redirected_to_a_url_with_a_password(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="httpx2")
    with serve(Answer) as (address, server):
        server.redirects = {"/f": address.replace("http://", "http://me:s3cret@") + "/g"}
        with pytest.raises(
            NetworkError, match="redirected to a URL that has a user name"
        ) as caught:
            download(f"{address}/f", tmp_path / "file")
    assert "s3cret" not in f"{caught.value} {caplog.text}"
    assert not (tmp_path / "file").exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://listed.test:8443/x",
        "https://listed.test:/x",
        "https://[2001:db8::1]/x",
        "https://[2001:db8::1]:8443/x",
        "http://h\u00f6st.test:80/x",
        "https://listed.test/@me:you/x?by=a@b.test#@c",
    ],
)
def test_a_url_without_a_password_works(url):
    client = Listed(base_url=url)
    client.fetch("a")
    client.fetch(url)
    assert len(client.requests) == 2


def test_the_address_of_a_proxy_can_have_a_password():
    assert Listed(proxy="http://me:s3cret@proxy.test:8080").proxy
    for proxy in ("http://me:s3c/ret@proxy.test", "http://me:s3cret@[proxy.test"):
        with pytest.raises(ConfigurationError, match=r"^proxy is malformed; a password") as caught:
            Listed(proxy=proxy)
        assert "s3c" not in str(caught.value)
    with pytest.raises(ConfigurationError, match=r"^proxy has no scheme") as caught:
        Listed(proxy="me:s3cret@proxy.test:8080")
    assert "s3cret" not in str(caught.value)


def test_the_address_for_tokens_cannot_have_a_password():
    with pytest.raises(ConfigurationError, match=r"^token_url has a user name") as caught:
        ClientCredentialsAuth("https://me:s3cret@id.test/token", "id", "secret")
    assert "s3cret" not in str(caught.value)


def test_basic_auth_sends_the_user_name_and_the_password():
    with serve(Answer) as (address, server):
        for auth in (BasicAuth("user", "pa55"), BasicAuth("user", "p\u00e4 :"), BasicAuth("key")):
            with Client(auth, base_url=address) as client:
                client.fetch("a")
    headers = [headers["authorization"] for _, headers in server.seen]
    assert headers == ["Basic dXNlcjpwYTU1", "Basic dXNlcjpww6QgOg==", "Basic a2V5Og=="]
    assert BasicAuth("user\n", " pa55\n").value == BasicAuth("user", "pa55").value
    for user, password in (("us:er", SECRET), ("user", "s3cret\nmore")):
        with pytest.raises(ConfigurationError, match=r"colon|line break") as caught:
            BasicAuth(user, password)
        assert "s3cret" not in str(caught.value)


class Listed(Client):
    """Four pages of two numbers each. The link to a next page repeats every parameter."""

    base_url = "https://listed.test"
    name = "listed"
    #: The parameter that says which page.
    cursor = "page"
    #: The whole link to the next page, in place of its own.
    link: str | None = None

    def __init__(self, auth: Auth | None = None, **options: Any) -> None:
        self.requests: list[Request] = []
        super().__init__(auth, transport=MockTransport(self.answer), **options)
        instant(self)

    def answer(self, request: Request) -> Response:
        self.requests.append(request)
        page = int(str(request.params.get(self.cursor, 0)))
        body: dict[str, Any] = {"items": [{"id": 2 * page}, {"id": 2 * page + 1}]}
        if page < 3:
            body["next"] = self.link or {**request.params, self.cursor: page + 1}
        return json_response(body)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        request = response.request
        following = None
        if isinstance(link := body.get("next"), str):
            following = Request.from_url(link)
        elif link:
            following = Request.get(request.url, **link)
        return Page(body["items"], following)


def ids(items: Any) -> list[int]:
    return [item["id"] for item in items]


class Chained(Auth):
    """Adds a key, and does not say what the parameter is called."""

    def apply(self, request: Request) -> Request:
        return request.with_params(key=SECRET)

    def secrets(self) -> tuple[str, ...]:
        return (SECRET,)


@pytest.mark.parametrize(
    ("cursor", "auth", "params"),
    [
        ("token", None, {}),
        ("key", None, {}),
        ("Token", None, {"token": SECRET}),
        ("token", QueryAuth("key", SECRET), {}),
        ("token", Chained(), {}),
        ("key", QueryAuth("app_key", SECRET), {"api_key": SECRET}),
    ],
)
@pytest.mark.parametrize("count", range(1, 8))
def test_a_cursor_called_token_or_key_does_not_start_the_list_again(cursor, auth, params, count):
    class Named(Listed):
        pass

    Named.cursor = cursor
    client = Named(auth)
    iterator = iter(client.paginate("x", params=params))
    given = ids([next(iterator) for _ in range(count)])
    saved = json.loads(json.dumps(iterator.checkpoint))
    iterator.close()
    assert auth is None or "s3cret" not in json.dumps(saved)
    client.requests.clear()
    assert given + ids(client.paginate("x", params=params).resume(saved)) == list(range(8))
    assert client.requests[0].params.get(cursor, "0") == str(count // 2)


class Keyed(Listed):
    """A client whose auth adds a parameter with a name of its own."""

    def __init__(self, **options: Any) -> None:
        super().__init__(QueryAuth("app_key", SECRET), **options)


@pytest.mark.parametrize("word", [f"q={SECRET}", f"app_key={SECRET}"])
def test_the_command_keeps_no_credential_that_the_client_holds(tmp_path, word):
    file = tmp_path / "list.checkpoint"

    def run(*options: str) -> tuple[int, list[int], str]:
        out, err = io.StringIO(), io.StringIO()
        given = ["listed", "paginate", "x", word, "--checkpoint", str(file), *options]
        status = cli.main(given, platforms={"listed": Keyed}, stdout=out, stderr=err)
        return status, ids(map(json.loads, out.getvalue().splitlines())), err.getvalue()

    assert run("--total", "3")[:2] == (0, [0, 1, 2])
    assert "s3cret" not in file.read_text()
    status, found, err = run()
    assert (status, found) == (0, [3, 4, 5, 6, 7]), err
    assert "s3cret" not in file.read_text() + err


@pytest.mark.parametrize("held", [SECRET, "s3cretkey"])
def test_a_parameter_of_the_auth_is_hidden_where_the_api_repeats_it(tmp_path, held):
    class Refuses(Listed):
        def _page(self, response: Response) -> Page[Item]:
            page = super()._page(response)
            if response.request.params.get("page") == "2":
                raise self._failure(response, NotFoundError, message=f"no page for {held}")
            return page

    file = tmp_path / "list.checkpoint"
    client = Refuses(QueryAuth("app_key", held))
    iterator = iter(client.paginate("x").resumable(file, every=0))
    with pytest.raises(NotFoundError) as caught:
        list(iterator)
    error = caught.value
    assert str(error).endswith("[GET x?app_key=REDACTED&page=2]")
    assert "app_key=REDACTED" in str(pickle.loads(pickle.dumps(error)))  # noqa: S301 - made above
    shown = f"{error} {error.request!r} {json.dumps(error.checkpoint)} {file.read_text()}"
    assert "s3cret" not in shown

    # The auth adds it again, in its new value.
    client = Listed(QueryAuth("app_key", RENEWED))
    assert ids(client.paginate("x").resumable(file)) == [4, 5, 6, 7]
    assert {str(request.params["app_key"]) for request in client.requests} == {RENEWED}


class Unnamed(Auth):
    """Adds a parameter, and does not say that it holds a credential."""

    def apply(self, request: Request) -> Request:
        return request.with_params(who=SECRET)

    def secrets(self) -> tuple[str, ...]:
        return (SECRET,)


def test_what_the_client_holds_is_hidden_whatever_it_is_called(caplog):
    caplog.set_level(logging.DEBUG)
    with serve(Answer) as (address, _), Client(Unnamed(), base_url=address) as client:
        client.fetch("a")
        client.fetch("b", params={"q": SECRET})
        request = client.send(Request.get("b", q=SECRET)).request
    assert "s3cret" not in caplog.text
    assert "a?who=REDACTED " in caplog.text
    assert request.describe() == "GET b?q=REDACTED"
    assert "s3cret" not in repr(request)


def test_what_the_client_holds_is_not_in_a_checkpoint_if_the_caller_gave_it():
    client = Listed(Unnamed())
    iterator = iter(client.paginate("x", params={"q": SECRET, "sort": "new"}))
    next(iterator)
    saved = iterator.checkpoint
    iterator.close()
    assert "s3cret" not in json.dumps(saved)
    assert '"sort": "new"' in json.dumps(saved)
    client.requests.clear()
    client.paginate("x", params={"q": SECRET, "sort": "new"}).resume(saved).collect()
    assert {str(request.params["q"]) for request in client.requests} == {SECRET}


@pytest.mark.parametrize("cursor", ["{user}_{page}", ["{user}", "{page}"]])
def test_a_place_with_a_credential_in_it_is_not_continued_from(cursor):
    def answer(request):
        given = request.params.get("cursor") or ["0"]
        page = int(str(given if isinstance(given, str) else given[-1]).split("_")[-1])
        following = json.loads(
            json.dumps(cursor).replace("{user}", "1234567890").replace("{page}", str(page + 1))
        )
        return json_response({"items": [{"id": page}], "next": following if page < 3 else None})

    class Site(Client):
        def _page(self, response):
            found = response.json()["next"]
            following = response.request.with_params(cursor=found) if found else None
            return Page(response.json()["items"], following)

    client = Site(
        CookieAuth({"user": "1234567890"}),
        base_url="https://site.test",
        transport=MockTransport(answer),
    )
    query = client.paginate("posts", params={"of": "1234567890"})
    assert [item["id"] for item in query] == [0, 1, 2, 3]
    iterator = iter(query)
    assert [next(iterator)["id"], next(iterator)["id"]] == [0, 1]
    saved = json.loads(json.dumps(iterator.checkpoint))
    assert "1234567890" not in json.dumps(saved)
    with pytest.raises(ConfigurationError, match="no place to continue from: cursor of"):
        query.resume(saved).collect()


def test_a_transport_of_httpx2_is_covered_whoever_makes_it(caplog, mode):
    # Every logger, in case httpx2 or what it uses writes the URL to another one.
    caplog.set_level(logging.INFO)

    async def fetch(client, transport):
        await client.afetch("a", params={"q": 1})
        await transport.aclose()

    with serve(Answer) as (address, _):
        transport = HttpxTransport() if mode == "sync" else AsyncHttpxTransport()
        client = Client(QueryAuth("app_key", SECRET), base_url=address, transport=transport)
        if mode == "sync":
            client.fetch("a", params={"q": 1})
            transport.close()
        else:
            asyncio.run(fetch(client, transport))
    assert "a?q=1&app_key=REDACTED " in caplog.text
    assert SECRET not in unquote(caplog.text)


@pytest.mark.parametrize(
    "name",
    [
        "auth_token",
        "oauth_token",
        "session_token",
        "my_api_key",
        "api-key",
        "Api-Key",
        "apiKey",
        "API_KEY",
        "auth[token]",
        "oauth_token_secret",
        "X-RapidAPI-Key",
        "x-rapidapi-key",
        "Ocp-Apim-Subscription-Key",
        "X-Access-Key",
        "X-Auth",
        "X-Token",
        "X-App-Secret",
    ],
)
def test_a_cassette_has_no_value_under_the_name_of_a_credential(name):
    assert Scrubber().value({name: "abc"}) == {name: "REDACTED"}
    assert Scrubber().text(f"/x?{name}=abc&a=1") == f"/x?{name}=REDACTED&a=1"


@pytest.mark.parametrize(
    "name",
    [
        "page_token",
        "nextToken",
        "X-Page-Token",
        "valid_token",
        "hide_secret",
        "sort_key",
        "keys",
        "",
    ],
)
def test_a_cassette_keeps_what_a_name_says_nothing_of(name):
    assert Scrubber().value({name: "abc"}) == {name: "abc"}


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("/x?t=s3cret%2FPass%2B1&a=1", "/x?t=REDACTED&a=1"),
        ("/x?t=s3cret%2fPass%2b1&a=1", "/x?t=REDACTED&a=1"),
        ("https://me:s3cret@api.test/x", "https://REDACTED@api.test/x"),
        ("https://api.test/x?auth-token=abc&page_token=2", None),
    ],
)
def test_a_cassette_has_no_credential_in_any_form(text, shown):
    shown = shown or "https://api.test/x?auth-token=REDACTED&page_token=2"
    assert Scrubber([SECRET]).text(text) == shown
    assert Scrubber([SECRET]).response(json_response({"next": text}))["json"] == {"next": shown}


@pytest.mark.parametrize("before", ["", "'https://", "https://api.test/x?token="])
@pytest.mark.parametrize(
    "unit",
    ["a.", "a", "aB", "-", "@", "a:", "://", "a://", "a://b@", "'a://b", "'a://b@'c", "a=", "%2F"],
)
def test_a_long_text_takes_no_longer_than_its_length(unit, before):
    scrubber = Scrubber([SECRET])
    text = before + unit * (200_000 // len(unit))
    started = time.process_time()
    scrubber.text(text)
    # It takes some tenths of a second, or minutes if it grows with the square of the length.
    assert time.process_time() - started < 5
