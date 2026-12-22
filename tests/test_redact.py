"""Credentials stay out of everything that is printed and saved.

The last tests here go over every place in ``PLACES`` for every way in ``WAYS`` to give a
credential, and the same for the command line. A new place where text leaves the library
goes into ``PLACES``, and a new way to give a credential into ``WAYS`` or ``COMMANDS``.
"""

from __future__ import annotations

import io
import json
import logging
import pickle
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, unquote

import httpx
import pytest

from socialreaper import (
    ApiError,
    BadRequestError,
    Client,
    ConfigurationError,
    Item,
    NetworkError,
    NotFoundError,
    Request,
    Response,
    cli,
)
from socialreaper.auth import Auth, BearerAuth, CookieAuth, HeaderAuth, QueryAuth
from socialreaper.http import Headers
from socialreaper.query import Fixed, Limited, Page, Paged, Query
from socialreaper.redact import BY_NAME, Redactor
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
from socialreaper.transport import HttpxTransport

from .test_client import Answer, serve

SECRET = "s3cret/Pass+1"
RENEWED = "n3w/Pass+2"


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
def test_the_name_of_a_credential_is_known_in_any_spelling(name):
    assert BY_NAME.named(name)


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
def test_a_name_that_can_be_something_else_is_left_alone(name):
    assert not BY_NAME.named(name)


def test_only_a_header_called_something_secret_is_a_credential():
    assert BY_NAME.named("Foo-Secret", header=True)
    assert not BY_NAME.named("Foo-Secret")


class Listed(Client):
    """Four pages of two numbers each. The link to a next page repeats every parameter."""

    base_url = "https://listed.test"
    name = "listed"
    #: The parameter that says which page.
    cursor = "page"

    def __init__(self, auth: Auth | None = None, **options: Any) -> None:
        self.requests: list[Request] = []
        super().__init__(auth, transport=MockTransport(self.answer), **options)
        instant(self)

    def answer(self, request: Request) -> Response:
        self.requests.append(request)
        page = int(str(request.params.get(self.cursor, 0)))
        body: dict[str, Any] = {"items": [{"id": 2 * page}, {"id": 2 * page + 1}]}
        if page < 3:
            body["next"] = {**request.params, self.cursor: page + 1}
        return json_response(body)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        request = response.request
        following = Request.get(request.url, **body["next"]) if "next" in body else None
        return Page(body["items"], following)


def ids(items: Any) -> list[int]:
    return [item["id"] for item in items]


def test_a_password_in_a_url_is_not_in_a_checkpoint_and_comes_back(tmp_path):
    file = tmp_path / "list.checkpoint"

    def query(client: Client, password: str) -> Any:
        return client.paginate(f"https://me:{password}@listed.test/x").resumable(file, every=0)

    client = Listed()
    iterator = iter(query(client, "s3cret%2FPass"))
    assert ids([next(iterator) for _ in range(5)]) == [0, 1, 2, 3, 4]
    iterator.save_checkpoint()
    for text in (file.read_text(), repr(iterator.checkpoint)):
        assert "s3cret" not in text
        assert "listed.test/x" in text

    # A renewed one goes on with the same query.
    client = Listed()
    assert ids(query(client, "n3w")) == [5, 6, 7]
    assert {request.url for request in client.requests} == {"https://me:n3w@listed.test/x"}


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
    assert "s3cret" not in json.dumps(saved)
    client.requests.clear()
    assert given + ids(client.paginate("x", params=params).resume(saved)) == list(range(8))
    assert client.requests[0].params.get(cursor, "0") == str(count // 2)


@pytest.mark.parametrize("name", ["access_token", "Password", "signature"])
def test_a_name_that_only_credentials_have_is_left_out_whatever_the_value(name):
    class Renews(Listed):
        def _page(self, response: Response) -> Page[Item]:
            page = super()._page(response)
            return Page(page.items, page.next and page.next.with_params(**{name: "n3w"}))

    iterator = iter(Renews().paginate("x", params={name: SECRET}))
    for _ in range(3):
        next(iterator)
    assert iterator.checkpoint is not None
    request = iterator.checkpoint["inner"]["request"]
    assert request["params"] == {name: "REDACTED", "page": "1"}


def refused(kind: type[Exception], call: Any, *args: Any, **options: Any) -> Exception:
    with pytest.raises(kind) as caught:
        call(*args, **options)
    return caught.value


#: What somebody writes whose password is "s3c/ret" or "s3c?ret". By the rules for URLs the host
#: ends before the password does, so the start of the password is the port.
BAD_PORTS = [
    "https://me:s3c/ret@listed.test/x",
    "https://me:s3c?ret@listed.test/x",
    "https://me:s3c#ret@listed.test/x",
    "HTTP://me:s3c/ret@listed.test/x",
    "https://me:s3c:s3c/ret@listed.test/x",
    "https://me:123456/ret@listed.test/x",
]


@pytest.mark.parametrize("url", BAD_PORTS)
def test_a_password_that_is_not_encoded_is_in_no_message(tmp_path, fetch, url, caplog):
    caplog.set_level(logging.DEBUG)
    client = Listed()
    file = tmp_path / "list.checkpoint"
    problem = "has an invalid port; a password in a URL has to be percent-encoded"
    raised = [
        refused(NetworkError, fetch, client, url),
        refused(NetworkError, download, url, tmp_path / "file"),
        refused(NetworkError, client.paginate(url).resumable(file).collect),
        refused(ConfigurationError, Listed, base_url=url),
        refused(ConfigurationError, Listed, proxy=url),
    ]
    scheme = url.partition("//")[0].lower()
    assert [str(error) for error in raised] == [
        f"listed: the URL {problem} [GET {scheme}//REDACTED]",
        f"the URL {problem} [GET {scheme}//REDACTED]",
        f"listed: the URL {problem} [GET {scheme}//REDACTED]",
        f"base_url {problem}",
        f"proxy {problem}",
    ]
    assert client.requests == []
    texts = [repr(Request.get(url)), caplog.text, *BY_NAME.words([url, f"u={url}", f"--u={url}"])]
    texts += [str(error.__cause__) for error in raised]
    if file.exists():
        texts.append(file.read_text())
    for text in texts:
        assert not {"me", "s3c", "ret", "123456"} & set(re.split(r"\W+", text)), text


@pytest.mark.parametrize(
    "url",
    [
        "https://listed.test:8443/x",
        "https://listed.test:/x",
        "https://[2001:db8::1]/x",
        "https://[2001:db8::1]:8443/x",
        "https://me:pass@[::1]:8443/x",
        "//listed.test:80/x",
        "http://h\u00f6st.test:80/x",
    ],
)
def test_a_url_with_a_port_that_is_one_works(url):
    client = Listed(base_url="https:" + url if url.startswith("//") else url)
    client.fetch("a")
    shown = url.replace("me:pass", "REDACTED")
    assert Request.get(url).describe() == f"GET {shown}"
    assert BY_NAME.words([url]) == [shown]


def test_an_address_with_colons_is_not_taken_for_one_with_a_password():
    uri = "at://did:plc:abc123/app.bsky.feed.post/1"
    assert BY_NAME.words([uri, f"uri={uri}"]) == [uri, f"uri={uri}"]


def test_the_password_of_a_url_goes_to_no_other_host():
    class Moves(Listed):
        def _page(self, response: Response) -> Page[Item]:
            page = super()._page(response)
            following = page.next and page.next.replace(url="https://it:s3cret@other.test/x")
            return Page(page.items, following)

    client = Moves()
    iterator = iter(client.paginate("https://me:pass@listed.test/x"))
    for _ in range(3):
        next(iterator)
    assert "s3cret" not in json.dumps(iterator.checkpoint)
    client.requests.clear()
    client.paginate("https://me:pass@listed.test/x").resume(iterator.checkpoint).collect()
    assert client.requests[0].url == "https://other.test/x"


def test_another_password_in_a_url_is_named_in_a_warning(tmp_path, caplog):
    file = tmp_path / "list.checkpoint"
    for user in ("me:one", "me:one", "you:two"):
        client = Listed()
        iterator = iter(client.paginate(f"https://{user}@listed.test/x").resumable(file, every=0))
        next(iterator)
        iterator.save_checkpoint()
    (record,) = caplog.records
    assert "the value of url is not the one of the last run" in record.getMessage()


class Keyed(Listed):
    """A client whose auth adds a parameter with a name of its own."""

    def __init__(self, **options: Any) -> None:
        super().__init__(QueryAuth("app_key", SECRET), **options)


@pytest.mark.parametrize(
    "words",
    [
        ("https://me:s3cret@listed.test/x",),
        ("https://listed.test/x?app_key=s3cret 1'2&a=1",),
        ("x", "app_key=s3cret"),
        ("x", "auth-token=s3cret"),
        ("x", "my_api_key=s3cret"),
        ("x", f"q={SECRET}"),
    ],
)
def test_the_command_keeps_no_credential_and_continues_with_a_new_one(tmp_path, words):
    file, clients = tmp_path / "list.checkpoint", []

    class Kept(Keyed):
        def __init__(self, **options: Any) -> None:
            super().__init__(**options)
            clients.append(self)

    def run(*words: str) -> tuple[int, list[int], str]:
        out, err = io.StringIO(), io.StringIO()
        given = ["listed", "paginate", *words, "--checkpoint", str(file)]
        status = cli.main(given, platforms={"listed": Kept}, stdout=out, stderr=err)
        return status, ids(map(json.loads, out.getvalue().splitlines())), err.getvalue()

    assert run(*words, "--total", "3")[:2] == (0, [0, 1, 2])
    assert "s3cret" not in file.read_text()
    renewed = words if SECRET in words[-1] else [word.replace("s3cret", "n3w") for word in words]
    status, found, err = run(*renewed)
    assert (status, found) == (0, [3, 4, 5, 6, 7]), err
    assert "s3cret" not in file.read_text() + err
    assert "n3w" not in file.read_text() + err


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


def test_the_same_parameter_is_ordinary_to_another_client():
    QueryAuth("app_key", SECRET)
    assert Request.get("x", app_key="abc").describe() == "GET x?app_key=abc"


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


@pytest.mark.parametrize(
    "value", ["ab'cdS3CRET", "'S3CRET", "ab%22cdS3CRET", 'ab"cdS3CRET', "S3CRET'"]
)
def test_a_quote_does_not_end_a_credential_in_the_log_of_httpx(tmp_path, caplog, value):
    caplog.set_level(logging.INFO, logger="httpx")
    with serve(Answer) as (address, _):
        url = f"{address}/f?key={value}&q=1"
        download(url, tmp_path / "file")
        with Client(retry=Retry(attempts=0)) as client:
            client.send(Request("GET", url))
            client.fetch(f"{address}/f", params={"q": 1, "key": value})
    lines = [record.getMessage() for record in caplog.records]
    shown = f'HTTP Request: GET {address}/f?key=REDACTED&q=1 "HTTP/1.1 200 OK"'
    assert lines == [shown, shown, shown.replace("key=REDACTED&q=1", "q=1&key=REDACTED")]


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("/f?key=ab'cd&q=1", "/f?key=REDACTED&q=1"),
        ('["/f?key=ab","/f?q=1"]', '["/f?key=REDACTED","/f?q=1"]'),
        (json.dumps(['/f?key=ab"cd']), '["/f?key=REDACTED"]'),
        ("['/f?key=ab', 'b']", "['/f?key=REDACTED', 'b']"),
        ('<a href="/f?key=ab">me</a>', '<a href="/f?key=REDACTED">me</a>'),
        ('</f?q=1&key=ab>; rel="next"', '</f?q=1&key=REDACTED>; rel="next"'),
        ("/f?key=ab\\u0026q=1", "/f?key=REDACTED\\u0026q=1"),
        ('<input key="ab">', '<input key="ab">'),
        (json.dumps('<input key="ab">'), json.dumps('<input key="ab">')),
    ],
)
def test_a_credential_in_a_link_ends_where_the_link_does(text, shown):
    assert Scrubber().text(text) == shown


@pytest.mark.parametrize("before", ["", "'https://", "https://api.test/x?token="])
@pytest.mark.parametrize(
    "unit",
    ["a.", "a", "aB", "-", "@", "a:", "://", "a://", "a://b@", "'a://b", "'a://b@'c", "a=", "%2F"],
)
def test_a_long_text_takes_no_longer_than_its_length(unit, before):
    redactor = Redactor(["app_key"], lambda: [SECRET])
    text = before + unit * (200_000 // len(unit))
    started = time.process_time()
    redactor.links(text)
    redactor.words([text])
    # It takes some tenths of a second, or minutes if it grows with the square of the length.
    assert time.process_time() - started < 5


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


@pytest.mark.parametrize(
    "given",
    [
        {"params": {"client_secret": SECRET}},
        {"headers": {"Authorization": f"Bearer {SECRET}"}},
        {"json": {"client_secret": SECRET}},
        {"json": {"auth": [{"password": SECRET}]}},
        {"json": {"token": {"value": SECRET}}},
        {"data": {"client_secret": SECRET}},
        {"data": {"token": ["other", SECRET]}},
        {"url": f"https://me:{quote(SECRET, safe='')}@listed.test/x"},
        {"url": f"https://{quote(SECRET, safe='')}@listed.test/x"},
    ],
    ids=str,
)
@pytest.mark.parametrize("answer", [SECRET, quote(SECRET, safe="")])
def test_a_credential_that_the_api_repeats_is_hidden_wherever_it_was_given(given, answer):
    body = {"message": f"me: bad secret {answer}", "code": answer}

    class Refuses(Client):
        base_url = "https://listed.test"

        def _error(self, response: Response) -> ApiError | None:
            if response.ok:
                return None
            said = response.json()
            return self._failure(response, message=said["message"], code=said["code"])

    client = Refuses(transport=MockTransport(lambda _: json_response(body, status=400)))
    with pytest.raises(BadRequestError) as caught:
        client.send(Request("POST", **{"url": "x", **given}))
    error = caught.value
    assert (error.message, error.code) == ("me: bad secret REDACTED", "REDACTED")
    assert "s3cret" not in f"{error} {error!r} {error.request!r} {error.response!r}"


def test_a_password_in_the_base_url_is_hidden_where_the_api_repeats_it():
    class Refuses(Client):
        def _page(self, response: Response) -> Page[Item]:
            raise self._failure(response, BadRequestError, message=f"me: bad password {RENEWED}")

    client = Refuses(
        base_url="https://me:n3w%2FPass%2B2@listed.test",
        transport=MockTransport(lambda _: json_response({})),
    )
    with pytest.raises(BadRequestError, match=r"^me: bad password REDACTED \("):
        client.paginate("x").collect()


def test_the_repr_of_a_response_has_its_size_and_no_credentials():
    client = Client(QueryAuth("app_key", SECRET), base_url="https://a.test")
    client._transport = MockTransport(
        lambda request: Response(
            200,
            Headers(
                [
                    ("Content-Type", "application/json"),
                    ("X-Api-Key", "s3cret"),
                    ("Link", '<https://me:s3cret@a.test/x?token=s3cret&page=2>; rel="next"'),
                    ("X-Echo", f"/x?app_key={quote(SECRET, safe='')}"),
                ]
            ),
            b'{"access_token": "s3cret"}',
            request,
        )
    )
    response = client.send(Request.get("x", password="s3cret"))
    assert repr(response) == (
        "Response(status=200, headers={'content-type': 'application/json', "
        "'x-api-key': 'REDACTED', "
        "'link': '<https://REDACTED@a.test/x?token=REDACTED&page=2>; rel=\"next\"', "
        "'x-echo': '/x?app_key=REDACTED'}, content=<26 bytes>, "
        "request=Request(method='GET', url='x', params={'password': 'REDACTED'}, headers={}, "
        "json=None, data=None), credentials_sent=True)"
    )
    headers = Headers([("Set-Cookie", "session=s3cret"), ("Location", "/x?token=s3cret")])
    shown = "{'set-cookie': 'REDACTED', 'location': '/x?token=REDACTED'}"
    assert repr(headers) == f"Headers({shown})"
    assert f"headers={shown}, content=<0 bytes>" in repr(
        Response(200, headers, b"", Request.get("x"))
    )
    assert response.headers["x-api-key"] == "s3cret"


def test_a_transport_of_httpx_is_covered_whoever_makes_it(caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    with serve(Answer) as (address, _):
        transport = HttpxTransport()
        client = Client(QueryAuth("app_key", SECRET), base_url=address, transport=transport)
        client.fetch("a", params={"q": 1})
        transport.close()
    assert "a?q=1&app_key=REDACTED " in caplog.text


# -- every way to give a credential, in every place where text leaves the library --

ENCODED = quote(SECRET, safe="")


class Repeats(Client):
    """Gives one page and then an error. Its API puts whatever it was sent into both."""

    base_url = "https://listed.test"
    name = "repeats"

    def __init__(self, auth: Auth | None = None, **options: Any) -> None:
        self.sent = ""
        self.cassette = Cassette("unused")
        inner = HttpxTransport(httpx.Client(transport=httpx.MockTransport(self.answer)))
        recording = RecordingTransport(inner, self.cassette, Scrubber([SECRET]))
        super().__init__(auth, transport=recording, retry=Retry(attempts=0), **options)

    def answer(self, request: httpx.Request) -> httpx.Response:
        parts = (request.url, dict(request.headers), request.content.decode())
        self.sent += " ".join(unquote(str(part)) for part in parts)
        headers = {"X-Echo": SECRET, "Link": f"<{request.url}>; rel=self"}
        if "page" in request.url.params:
            error = {"message": f"page 2 is not for {SECRET} or {ENCODED}", "code": SECRET}
            return httpx.Response(400, json={"error": error}, headers=headers)
        body = {"items": [{"id": 1}], "next": str(request.url.copy_merge_params({"page": 2}))}
        return httpx.Response(200, json=body, headers=headers)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        following = Request.from_url(body["next"])
        request = response.request.replace(url=following.url, params=following.params)
        return Page(body["items"], request)

    def posts(self, path: str, *, my_api_key: str | None = None, **params: Any) -> Query[Item]:
        """A list that takes a key of its own."""
        request = Request.get(path, my_api_key=my_api_key, **params)
        return Query(self, Paged(request, self._page))


class Run:
    """A query that stopped at an error on its second page."""

    def __init__(self, auth: Auth | None, given: dict[str, Any], folder: Any, log: Any) -> None:
        self.client = client = Repeats(auth)
        self.file = folder / "run.checkpoint"
        self.request = Request("POST", **{"url": "https://listed.test/x", **given})
        query = Query(client, Limited(Paged(self.request, client._page), None))
        iterator = iter(query.resumable(self.file, every=0))
        assert next(iterator) == {"id": 1}
        iterator.save_checkpoint()
        self.first = self.file.read_text()
        self.checkpoint = iterator.checkpoint
        with pytest.raises(BadRequestError) as caught:
            next(iterator)
        self.error = caught.value
        # A parent whose id has a password in it, and which fails with the error above.
        failing = self.request.replace(
            url=self.request.url, params={**self.request.params, "page": 2}
        )
        parents = Query(client, Fixed([{"id": f"https://me:{ENCODED}@listed.test/1"}]))
        children = parents._each(lambda _: Paged(failing, client._page), Query)
        iterator = iter(children.skip_errors(BadRequestError).resumable(folder / "skipped"))
        assert list(iterator) == []
        self.skipped = f"{iterator.first_skipped} {(folder / 'skipped').read_text()}"
        full = Page([], capped=f"more is at https://me:{ENCODED}@listed.test/2")
        assert Query(client, Paged(self.request, lambda _: full)).collect() == []
        self.log = log
        client.cassette.path = folder / "cassette.json"
        client.cassette.save()

    def logged(self, name: str) -> str:
        return "\n".join(r.getMessage() for r in self.log.records if r.name == name)


#: A client's auth, and what the caller puts into the request.
WAYS: dict[str, tuple[Auth | None, dict[str, Any]]] = {
    "parameter": (None, {"params": {"my_api_key": SECRET}}),
    "parameter that can be a cursor": (None, {"params": {"token": SECRET}}),
    "header": (None, {"headers": {"X-RapidAPI-Key": SECRET}}),
    "Authorization": (None, {"headers": {"authorization": f"Bearer {SECRET}"}}),
    "json": (None, {"json": {"auth": {"client_secret": SECRET}}}),
    "data": (None, {"data": {"password": SECRET}}),
    "query of the URL": (None, {"url": f"https://listed.test/x?auth-token={ENCODED}"}),
    "password of the URL": (None, {"url": f"https://me:{ENCODED}@listed.test/x"}),
    "BearerAuth": (BearerAuth(SECRET), {}),
    "CookieAuth": (CookieAuth({"session": SECRET}), {"headers": {"X-Session": SECRET}}),
    "HeaderAuth with a name of its own": (HeaderAuth("X-App", SECRET), {"json": {"q": SECRET}}),
    "QueryAuth with a name of its own": (QueryAuth("app_key", SECRET), {}),
}

#: What each place has to show of a run, so that no test passes on an empty text.
PLACES: dict[str, tuple[str, Callable[[Run], str]]] = {
    "describe": ("POST ", lambda run: run.error.request.describe()),
    "repr of the request": ("Request(", lambda run: repr(run.error.request)),
    "repr of the response": ("status=400", lambda run: repr(run.error.response)),
    "error": ("page 2 is not for REDACTED or REDACTED", lambda run: str(run.error)),
    "repr of the error": ("page 2", lambda run: f"{run.error!r} {run.error.args}"),
    "code of the error": ("REDACTED", lambda run: str(run.error.code)),
    "error after a pickle": ("page 2", lambda run: str(pickle.loads(pickle.dumps(run.error)))),  # noqa: S301
    "log of socialreaper": ("repeats: POST ", lambda run: run.logged("socialreaper")),
    "log of a platform's cap": ("more is at", lambda run: run.logged("socialreaper")),
    "log of a skipped parent": ("skipping after", lambda run: run.logged("socialreaper")),
    "skipped parents": ("page 2 is not for REDACTED", lambda run: run.skipped),
    "log of httpx": ('"HTTP/1.1 400', lambda run: run.logged("httpx")),
    "checkpoint": ('"page": "2"', lambda run: json.dumps(run.checkpoint)),
    "checkpoint of the error": ('"page": "2"', lambda run: json.dumps(run.error.checkpoint)),
    "file of resumable()": ('"page": "2"', lambda run: run.first + run.file.read_text()),
    "cassette": ('"page": "2"', lambda run: run.client.cassette.path.read_text()),
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("way", WAYS)
def test_no_way_to_give_a_credential_shows_it_in_any_place(tmp_path, caplog, way, place):
    caplog.set_level(logging.DEBUG)
    run = Run(*WAYS[way], tmp_path, caplog)
    marker, text = PLACES[place][0], PLACES[place][1](run)
    assert SECRET in run.client.sent
    assert marker in text
    # Neither as it is, nor encoded, nor a part of it.
    assert "s3cret" not in text
    assert "Pass" not in text


#: Words of a command that has a credential in them. The client's auth adds app_key itself.
COMMANDS = {
    "parameter": ["paginate", "x", f"auth-token={SECRET}"],
    "-P": ["posts", "x", "-P", f"X-Api-Key={SECRET}"],
    "parameter of the auth": ["paginate", "x", f"app_key={SECRET}"],
    "parameter with the value of the auth": ["paginate", "x", f"q={SECRET}"],
    "query of a URL": ["paginate", f"https://listed.test/x?a=1&access_token={ENCODED}"],
    "password of a URL": ["paginate", f"https://me:{ENCODED}@listed.test/x"],
    "option": ["posts", "x", "--my-api-key", SECRET],
    "option with =": ["posts", "x", f"--my-api-key={SECRET}"],
}


@pytest.mark.parametrize("way", COMMANDS)
def test_no_way_to_give_the_command_a_credential_shows_it(tmp_path, caplog, way):
    caplog.set_level(logging.DEBUG)
    clients: list[Repeats] = []

    class Held(Repeats):
        def __init__(self, **options: Any) -> None:
            super().__init__(QueryAuth("app_key", SECRET), **options)
            clients.append(self)

    file, out, err = tmp_path / "run.checkpoint", io.StringIO(), io.StringIO()
    words = ["repeats", *COMMANDS[way], "--checkpoint", str(file)]
    assert cli.main(words, platforms={"repeats": Held}, stdout=out, stderr=err) == 1
    assert SECRET in clients[0].sent
    saved = file.read_text()
    assert '"page": "2"' in saved
    assert '"command": ["repeats", ' in saved
    assert "page 2 is not for REDACTED" in err.getvalue()
    for text in (saved, err.getvalue(), caplog.text):
        assert "s3cret" not in text
        assert "Pass" not in text
